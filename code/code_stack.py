import os
import os.path as path
import re
from aws_cdk import (
    Duration,
    Stack,
    Aws,
    RemovalPolicy,
    CfnOutput,
    aws_ec2 as ec2,
    aws_ecs as ecs,
    aws_kms as kms,
    aws_iam as iam,
    aws_s3 as s3,
    aws_bedrock as bedrock,
    aws_glue as glue,
    aws_lambda as lambda_,
    aws_logs as logs,
    aws_s3_deployment as s3deploy,
    aws_ecs_patterns as ecs_patterns,
    aws_elasticloadbalancingv2 as elbv2,
)
from constructs import Construct
from aws_cdk.aws_ecr_assets import Platform
from cdk_nag import NagSuppressions

SAGEMAKER_PRICING_DESTINATION_PREFIX = "source_data"
ATHENA_RESULTS_PREFIX = "athena-results"
ASSETS_FOLDER_NAME = "assets"

DOCUMENTATION_URL = "https://docs.aws.amazon.com/sagemaker/latest/dg"
# The site's robots.txt sets a crawl delay of 5 seconds, so indexing the whole
# guide (about 2,500 pages) takes over 3 hours. An empty string matches all pages.
DOCUMENTATION_TOPICS = [
    "whatis",
    "how-it-works",
    "train-model",
    "distributed-training",
    "model-managed-spot",
    "deploy-model",
    "realtime-endpoints",
    "serverless-endpoints",
    "async-inference",
    "batch-transform",
    "multi-model",
    "inference-pipeline",
    "inference-recommender",
    "endpoint-auto-scaling",
    "model-monitor",
]

# Keep in sync with the models used by code/lambda-container.
GLOBAL_INFERENCE_PROFILE_IDS = [
    "global.anthropic.claude-haiku-4-5-20251001-v1:0",
    "global.anthropic.claude-sonnet-5",
]
EMBEDDING_MODEL_ID = "cohere.embed-v4:0"


class CodeStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        logging_context = dict(self.node.try_get_context("logging"))
        kms_key = self.create_kms_key()
        access_log_bucket = self.create_access_log_bucket()
        sagemaker_bucket = self.create_pricing_bucket(kms_key, access_log_bucket)
        knowledge_base = self.create_knowledge_base(kms_key)
        self.upload_files_to_s3(sagemaker_bucket)
        glue_database, _ = self.create_glue_database(sagemaker_bucket, kms_key)
        lambda_function = self.create_lambda_function(
            knowledge_base,
            sagemaker_bucket,
            kms_key,
            glue_database,
            logging_context,
        )
        self.create_streamlit_app(
            lambda_function, logging_context, kms_key, access_log_bucket
        )
        self.suppress_reviewed_iam_findings()

    def create_kms_key(self):
        # Creating new KMS key and configure it for S3 object encryption
        kms_key = kms.Key(
            self,
            "KMSKey",
            alias=f"alias/{Aws.STACK_NAME}/genai_key",
            enable_key_rotation=True,
            pending_window=Duration.days(7),
            removal_policy=RemovalPolicy.DESTROY,
        )
        kms_key.grant_encrypt_decrypt(
            iam.ServicePrincipal(f"logs.{Aws.REGION}.amazonaws.com")
        )

        return kms_key

    def create_access_log_bucket(self) -> s3.Bucket:
        # Load balancers can deliver access logs only to buckets that use SSE-S3.
        bucket = s3.Bucket(
            self,
            "AccessLogBucket",
            removal_policy=RemovalPolicy.DESTROY,
            encryption=s3.BucketEncryption.S3_MANAGED,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            versioned=True,
            lifecycle_rules=[
                s3.LifecycleRule(
                    expiration=Duration.days(90),
                    noncurrent_version_expiration=Duration.days(1),
                )
            ],
        )
        NagSuppressions.add_resource_suppressions(
            bucket,
            suppressions=[
                {
                    "id": "AwsSolutions-S1",
                    "reason": "This bucket is the destination for access logs",
                }
            ],
        )
        CfnOutput(self, "AccessLogsBucket", value=bucket.bucket_name)
        return bucket

    def create_pricing_bucket(
        self, kms_key: kms.Key, access_log_bucket: s3.Bucket
    ) -> s3.Bucket:
        sagemaker_bucket = s3.Bucket(
            self,
            "SagemakerPricingBucket",
            bucket_name=f"{Aws.STACK_NAME}-sagemaker-pricing-{Aws.ACCOUNT_ID}",
            versioned=True,
            removal_policy=RemovalPolicy.DESTROY,
            encryption=s3.BucketEncryption.KMS,
            encryption_key=kms_key,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            server_access_logs_bucket=access_log_bucket,
            server_access_logs_prefix="s3/",
        )
        CfnOutput(self, "PricingBucket", value=sagemaker_bucket.bucket_name)
        return sagemaker_bucket

    def create_knowledge_base(self, kms_key: kms.Key) -> bedrock.CfnKnowledgeBase:
        knowledge_base_role = iam.Role(
            self,
            "KnowledgeBaseRole",
            assumed_by=iam.ServicePrincipal(
                "bedrock.amazonaws.com",
                conditions={
                    "StringEquals": {"aws:SourceAccount": Aws.ACCOUNT_ID},
                    "ArnLike": {
                        "aws:SourceArn": f"arn:{Aws.PARTITION}:bedrock:{Aws.REGION}:{Aws.ACCOUNT_ID}:knowledge-base/*"
                    },
                },
            ),
        )
        knowledge_base = bedrock.CfnKnowledgeBase(
            self,
            "KnowledgeBase",
            name=f"{Aws.STACK_NAME}-docs",
            description="Amazon SageMaker AI Developer Guide",
            role_arn=knowledge_base_role.role_arn,
            knowledge_base_configuration=bedrock.CfnKnowledgeBase.KnowledgeBaseConfigurationProperty(
                type="MANAGED",
                managed_knowledge_base_configuration=bedrock.CfnKnowledgeBase.ManagedKnowledgeBaseConfigurationProperty(
                    embedding_model_type="MANAGED",
                    server_side_encryption_configuration=bedrock.CfnKnowledgeBase.ManagedKnowledgeBaseServerSideEncryptionConfigurationProperty(
                        kms_key_arn=kms_key.key_arn
                    ),
                ),
            ),
        )
        data_source = bedrock.CfnDataSource(
            self,
            "DocumentationDataSource",
            name=f"{Aws.STACK_NAME}-sagemaker-docs",
            knowledge_base_id=knowledge_base.attr_knowledge_base_id,
            data_source_configuration=bedrock.CfnDataSource.DataSourceConfigurationProperty(
                type="MANAGED_KNOWLEDGE_BASE_CONNECTOR",
                managed_knowledge_base_connector_configuration=bedrock.CfnDataSource.ManagedKnowledgeBaseConnectorConfigurationProperty(
                    connector_parameters={
                        "type": "WEB",
                        "version": "1",
                        "connectionConfiguration": {
                            "siteMapUrls": [f"{DOCUMENTATION_URL}/sitemap.xml"],
                            "authType": "NO_AUTH",
                        },
                        "crawlConfiguration": {
                            "crawlDepth": 0,
                            "maxCrawledUrlsPerMinute": 12,
                        },
                        "filterConfiguration": {
                            "inclusionPatterns": [
                                f"{re.escape(DOCUMENTATION_URL)}/{topic}.*"
                                for topic in DOCUMENTATION_TOPICS
                            ]
                        },
                    }
                ),
            ),
        )
        CfnOutput(
            self, "KnowledgeBaseId", value=knowledge_base.attr_knowledge_base_id
        )
        CfnOutput(self, "DataSourceId", value=data_source.attr_data_source_id)
        return knowledge_base

    def upload_files_to_s3(self, sagemaker_bucket):
        # Uploading files to S3 bucket
        s3deploy.BucketDeployment(
            self,
            "SagemakerPricingDeployment",
            sources=[
                s3deploy.Source.asset(
                    path.join(os.getcwd(), ASSETS_FOLDER_NAME, "sagemaker_source")
                )
            ],
            destination_bucket=sagemaker_bucket,
            retain_on_delete=False,
            prune=False,
            memory_limit=512,
            destination_key_prefix=SAGEMAKER_PRICING_DESTINATION_PREFIX,
        )
        return

    def create_glue_database(self, sagemaker_bucket, kms_key):
        # Create IAM role for Glue Crawlers
        glue_role = iam.Role(
            self,
            "GlueRole",
            assumed_by=iam.ServicePrincipal("glue.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSGlueServiceRole"
                )
            ],
        )
        sagemaker_bucket.grant_read(glue_role)
        kms_key.grant_encrypt_decrypt(glue_role)
        glue_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                resources=[
                    f"arn:{Aws.PARTITION}:logs:{Aws.REGION}:{Aws.ACCOUNT_ID}:log-group:/aws-glue/*"
                ],
                actions=["logs:AssociateKmsKey"],
            )
        )
        # # Create Glue database
        glue_database = glue.CfnDatabase(
            self,
            "SagemakerPricingDatabase",
            catalog_id=Aws.ACCOUNT_ID,
            database_input=glue.CfnDatabase.DatabaseInputProperty(
                name=f"{Aws.STACK_NAME}-pricing-db"
            ),
        )

        cfn_security_configuration = glue.CfnSecurityConfiguration(
            self,
            "SecurityConfiguration",
            encryption_configuration=glue.CfnSecurityConfiguration.EncryptionConfigurationProperty(
                cloud_watch_encryption=glue.CfnSecurityConfiguration.CloudWatchEncryptionProperty(
                    cloud_watch_encryption_mode="SSE-KMS", kms_key_arn=kms_key.key_arn
                ),
                s3_encryptions=[
                    glue.CfnSecurityConfiguration.S3EncryptionProperty(
                        kms_key_arn=kms_key.key_arn, s3_encryption_mode="SSE-KMS"
                    )
                ],
                job_bookmarks_encryption=glue.CfnSecurityConfiguration.JobBookmarksEncryptionProperty(
                    job_bookmarks_encryption_mode="CSE-KMS",
                    kms_key_arn=kms_key.key_arn,
                ),
            ),
            name=f"{Aws.STACK_NAME}-security-config",
        )

        cfn_crawler = glue.CfnCrawler(
            self,
            "SagemakerPricingCrawler",
            role=glue_role.role_name,
            crawler_security_configuration=cfn_security_configuration.name,
            targets=glue.CfnCrawler.TargetsProperty(
                s3_targets=[
                    glue.CfnCrawler.S3TargetProperty(
                        path=f"s3://{sagemaker_bucket.bucket_name}/{SAGEMAKER_PRICING_DESTINATION_PREFIX}/asynchronous_inference_price/",
                    ),
                    glue.CfnCrawler.S3TargetProperty(
                        path=f"s3://{sagemaker_bucket.bucket_name}/{SAGEMAKER_PRICING_DESTINATION_PREFIX}/inference_accelerator_price/",
                    ),
                    glue.CfnCrawler.S3TargetProperty(
                        path=f"s3://{sagemaker_bucket.bucket_name}/{SAGEMAKER_PRICING_DESTINATION_PREFIX}/real_time_inference_price/",
                    ),
                    glue.CfnCrawler.S3TargetProperty(
                        path=f"s3://{sagemaker_bucket.bucket_name}/{SAGEMAKER_PRICING_DESTINATION_PREFIX}/training_price/",
                    ),
                ]
            ),
            database_name=glue_database.ref,
            description="Crawler job for Sagemaker pricing",
            name=f"{Aws.STACK_NAME}-sagemaker-pricing-crawler",
        )
        NagSuppressions.add_resource_suppressions(
            cfn_crawler,
            suppressions=[
                {
                    "id": "AwsSolutions-GL1",
                    "reason": "Logs encryption enabled for the crawler. False positive warning",
                }
            ],
        )

        return glue_database, cfn_crawler

    def create_lambda_function(
        self,
        knowledge_base,
        sagemaker_bucket,
        kms_key,
        glue_database,
        logging_context,
    ):
        # Create AWS Lambda function
        ecr_image = lambda_.EcrImageCode.from_asset_image(
            directory=path.join(os.getcwd(), "code", "lambda-container"),
            platform=Platform.LINUX_ARM64,
        )

        # Create IAM role for Lambda function
        lambda_role = iam.Role(
            self,
            "LambdaRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                ),
            ],
        )
        self.grant_athena_read_only(lambda_role, glue_database)
        self.grant_bedrock_invoke(lambda_role)

        lambda_function = lambda_.Function(
            self,
            "LambdaFunction",
            function_name=f"{Aws.STACK_NAME}-chat-lambda",
            description="Lambda code for GenAI Chat Assistant",
            architecture=lambda_.Architecture.ARM_64,
            handler=lambda_.Handler.FROM_IMAGE,
            runtime=lambda_.Runtime.FROM_IMAGE,
            code=ecr_image,
            environment={
                "KNOWLEDGE_BASE_ID": knowledge_base.attr_knowledge_base_id,
                "PRICING_DATA_SOURCE_BUCKET_NAME": sagemaker_bucket.bucket_name,
                "SAGEMAKER_PRICING_DATABASE": glue_database.ref,
                "LOG_LEVEL": logging_context["lambda_log_level"],
            },
            environment_encryption=kms_key,
            role=lambda_role,
            log_group=self.create_log_group("LambdaLogGroup", kms_key),
            timeout=Duration.minutes(15),
            memory_size=2048,
        )

        sagemaker_bucket.grant_read(
            lambda_role, f"{SAGEMAKER_PRICING_DESTINATION_PREFIX}/*"
        )
        sagemaker_bucket.grant_read(lambda_role, f"{ATHENA_RESULTS_PREFIX}/*")
        sagemaker_bucket.grant_put(lambda_role, f"{ATHENA_RESULTS_PREFIX}/*")
        lambda_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                resources=[knowledge_base.attr_knowledge_base_arn],
                actions=["bedrock:Retrieve"],
            )
        )

        CfnOutput(self, "LambdaName", value=lambda_function.function_name)
        return lambda_function

    def grant_athena_read_only(
        self, role: iam.Role, glue_database: glue.CfnDatabase
    ) -> None:
        # The SQL is written by a model from user input, so the role must not be
        # able to change the Glue Data Catalog whatever statement is generated.
        athena_arn = f"arn:{Aws.PARTITION}:athena:{Aws.REGION}:{Aws.ACCOUNT_ID}"
        glue_arn = f"arn:{Aws.PARTITION}:glue:{Aws.REGION}:{Aws.ACCOUNT_ID}"
        role.add_to_policy(
            iam.PolicyStatement(
                actions=[
                    "athena:StartQueryExecution",
                    "athena:StopQueryExecution",
                    "athena:GetQueryExecution",
                    "athena:GetQueryResults",
                    "athena:GetWorkGroup",
                ],
                resources=[f"{athena_arn}:workgroup/primary"],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                actions=["athena:GetTableMetadata", "athena:ListTableMetadata"],
                # IAM compares this ARN case-sensitively, and PyAthena sends the
                # catalog name in lowercase.
                resources=[f"{athena_arn}:datacatalog/awsdatacatalog"],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                actions=[
                    "glue:GetDatabase",
                    "glue:GetTable",
                    "glue:GetTables",
                    "glue:GetPartition",
                    "glue:GetPartitions",
                ],
                resources=[
                    f"{glue_arn}:catalog",
                    f"{glue_arn}:database/{glue_database.ref}",
                    f"{glue_arn}:table/{glue_database.ref}/*",
                ],
            )
        )

    def grant_bedrock_invoke(self, role: iam.Role) -> None:
        bedrock_arn = f"arn:{Aws.PARTITION}:bedrock:{Aws.REGION}"
        for profile_id in GLOBAL_INFERENCE_PROFILE_IDS:
            profile_arn = (
                f"{bedrock_arn}:{Aws.ACCOUNT_ID}:inference-profile/{profile_id}"
            )
            model_id = profile_id.removeprefix("global.")
            role.add_to_policy(
                iam.PolicyStatement(
                    actions=["bedrock:InvokeModel"], resources=[profile_arn]
                )
            )
            role.add_to_policy(
                iam.PolicyStatement(
                    actions=["bedrock:InvokeModel"],
                    resources=[
                        f"{bedrock_arn}::foundation-model/{model_id}",
                        f"arn:{Aws.PARTITION}:bedrock:::foundation-model/{model_id}",
                    ],
                    conditions={
                        "StringEquals": {"bedrock:InferenceProfileArn": profile_arn}
                    },
                )
            )
        role.add_to_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel"],
                resources=[f"{bedrock_arn}::foundation-model/{EMBEDDING_MODEL_ID}"],
            )
        )

    def create_log_group(self, construct_id: str, kms_key: kms.Key) -> logs.LogGroup:
        return logs.LogGroup(
            self,
            construct_id,
            encryption_key=kms_key,
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )

    def create_streamlit_app(
        self,
        lambda_function: lambda_.Function,
        logging_context: dict,
        kms_key: kms.Key,
        access_log_bucket: s3.Bucket,
    ) -> ecs_patterns.ApplicationLoadBalancedFargateService:
        # Create a VPC
        vpc = ec2.Vpc(
            self,
            "DemoVPC",
            max_azs=2,
            vpc_name=f"{Aws.STACK_NAME}-vpc",
            subnet_configuration=[
                ec2.SubnetConfiguration(
                    name="Public",
                    subnet_type=ec2.SubnetType.PUBLIC,
                    map_public_ip_on_launch=False,
                ),
                ec2.SubnetConfiguration(
                    name="Private", subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS
                ),
            ],
        )
        vpc.add_flow_log(
            "FlowLog",
            destination=ec2.FlowLogDestination.to_cloud_watch_logs(
                self.create_log_group("FlowLogGroup", kms_key)
            ),
        )

        # Create ECS cluster
        cluster = ecs.Cluster(
            self,
            "DemoCluster",
            cluster_name=f"{Aws.STACK_NAME}-ecs-cluster",
            container_insights_v2=ecs.ContainerInsights.ENABLED,
            vpc=vpc,
        )

        # Build Dockerfile from local folder and push to ECR
        image = ecs.ContainerImage.from_asset(
            path.join(os.getcwd(), "code", "streamlit-app"),
            platform=Platform.LINUX_ARM64,
        )

        #  Create Fargate service
        fargate_service = ecs_patterns.ApplicationLoadBalancedFargateService(
            self,
            "AppService",
            cluster=cluster,
            cpu=2048,
            desired_count=1,
            task_image_options=ecs_patterns.ApplicationLoadBalancedTaskImageOptions(
                image=image,
                container_port=8501,
                environment={
                    "LAMBDA_FUNCTION_NAME": lambda_function.function_name,
                    "LAMBDA_FUNCTION_ARN": lambda_function.function_arn,
                    "LOG_LEVEL": logging_context["streamlit_log_level"],
                },
                log_driver=ecs.LogDrivers.aws_logs(
                    stream_prefix="streamlit",
                    log_group=self.create_log_group("StreamlitLogGroup", kms_key),
                ),
            ),
            service_name=f"{Aws.STACK_NAME}-chat-service",
            memory_limit_mib=4096,
            public_load_balancer=False,
            open_listener=False,
            enable_execute_command=True,
            listener_port=8080,
            min_healthy_percent=100,
            platform_version=ecs.FargatePlatformVersion.LATEST,
            runtime_platform=ecs.RuntimePlatform(
                operating_system_family=ecs.OperatingSystemFamily.LINUX,
                cpu_architecture=ecs.CpuArchitecture.ARM64,
            ),
        )
        self.enable_load_balancer_logs(
            fargate_service.load_balancer, access_log_bucket
        )
        NagSuppressions.add_resource_suppressions(
            fargate_service,
            suppressions=[
                {
                    "id": "AwsSolutions-ECS2",
                    "reason": "Environment variables needed for accessing lambda",
                }
            ],
            apply_to_children=True,
        )

        # Add policies to task role
        lambda_function.grant_invoke(fargate_service.task_definition.task_role)

        # Setup task auto-scaling
        scaling = fargate_service.service.auto_scale_task_count(max_capacity=3)
        scaling.scale_on_cpu_utilization(
            "CpuScaling",
            target_utilization_percent=50,
            scale_in_cooldown=Duration.seconds(60),
            scale_out_cooldown=Duration.seconds(60),
        )

        CfnOutput(self, "ClusterName", value=cluster.cluster_name)
        CfnOutput(self, "ServiceName", value=fargate_service.service.service_name)

        return fargate_service

    def enable_load_balancer_logs(
        self,
        load_balancer: elbv2.ApplicationLoadBalancer,
        access_log_bucket: s3.Bucket,
    ) -> None:
        # ApplicationLoadBalancer.log_access_logs() needs a Region at synthesis
        # time, which an environment-agnostic stack does not have.
        prefix = "load-balancer"
        access_log_bucket.add_to_resource_policy(
            iam.PolicyStatement(
                principals=[
                    iam.ServicePrincipal("logdelivery.elasticloadbalancing.amazonaws.com")
                ],
                actions=["s3:PutObject"],
                resources=[
                    access_log_bucket.arn_for_objects(
                        f"{prefix}/AWSLogs/{Aws.ACCOUNT_ID}/*"
                    )
                ],
                conditions={"StringEquals": {"aws:SourceAccount": Aws.ACCOUNT_ID}},
            )
        )
        load_balancer.set_attribute("access_logs.s3.enabled", "true")
        load_balancer.set_attribute(
            "access_logs.s3.bucket", access_log_bucket.bucket_name
        )
        load_balancer.set_attribute("access_logs.s3.prefix", prefix)
        load_balancer.set_attribute(
            "routing.http.drop_invalid_header_fields.enabled", "true"
        )
        load_balancer.node.add_dependency(access_log_bucket.policy)

    def suppress_reviewed_iam_findings(self) -> None:
        cdk_grants = {
            "id": "AwsSolutions-IAM5",
            "reason": "Action wildcards generated by CDK grants, limited to this stack's bucket and key",
            "applies_to": [
                {"regex": r"/^Action::(s3|kms):[A-Za-z]+\*$/"},
                {
                    "regex": r"/^Resource::<SagemakerPricingBucket[A-Z0-9]+\.Arn>\/.*\*$/"
                },
            ],
        }
        lambda_logging = {
            "id": "AwsSolutions-IAM4",
            "reason": "Grants only the CloudWatch Logs access that a Lambda function needs",
            "applies_to": [
                "Policy::arn:<AWS::Partition>:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
            ],
        }

        def iam5(reason: str, *resources: str) -> dict:
            return {
                "id": "AwsSolutions-IAM5",
                "reason": reason,
                "applies_to": [f"Resource::{resource}" for resource in resources],
            }

        account_scope = "<AWS::Region>:<AWS::AccountId>"
        suppressions = {
            "GlueRole": [
                cdk_grants,
                iam5(
                    "The crawler creates its log group at run time under /aws-glue/",
                    f"arn:<AWS::Partition>:logs:{account_scope}:log-group:/aws-glue/*",
                ),
                {
                    "id": "AwsSolutions-IAM4",
                    "reason": "AWS Glue service role policy for crawlers",
                    "applies_to": [
                        "Policy::arn:<AWS::Partition>:iam::aws:policy/service-role/AWSGlueServiceRole"
                    ],
                },
            ],
            "LambdaRole": [
                cdk_grants,
                lambda_logging,
                iam5(
                    "Read-only access to the tables that the crawler creates in this stack's database",
                    f"arn:<AWS::Partition>:glue:{account_scope}:table/<SagemakerPricingDatabase>/*",
                ),
            ],
            "AppService/TaskDef/TaskRole": [
                iam5(
                    "The ssmmessages actions used by ECS Exec have no resource-level permissions",
                    "*",
                ),
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": "Versions and aliases of this stack's function only",
                    "applies_to": [
                        {"regex": r"/^Resource::<LambdaFunction[A-Z0-9]+\.Arn>:\*$/"}
                    ],
                },
            ],
            "AppService/TaskDef/ExecutionRole": [
                iam5(
                    "ecr:GetAuthorizationToken has no resource-level permissions", "*"
                )
            ],
        }
        for construct_path, rules in suppressions.items():
            NagSuppressions.add_resource_suppressions_by_path(
                self,
                f"/{self.stack_name}/{construct_path}",
                rules,
                apply_to_children=True,
            )

        for construct in self.node.children:
            if construct.node.id.startswith("Custom::CDKBucketDeployment"):
                NagSuppressions.add_resource_suppressions(
                    construct,
                    [
                        cdk_grants,
                        lambda_logging,
                        {
                            "id": "AwsSolutions-IAM5",
                            "reason": "Read access to the CDK bootstrap assets bucket",
                            "applies_to": [
                                {
                                    "regex": r"/^Resource::arn:<AWS::Partition>:s3:::cdk-hnb659fds-assets-.+\/\*$/"
                                }
                            ],
                        },
                        {
                            "id": "AwsSolutions-L1",
                            "reason": "Runtime is managed by the CDK BucketDeployment construct",
                        },
                    ],
                    apply_to_children=True,
                )
