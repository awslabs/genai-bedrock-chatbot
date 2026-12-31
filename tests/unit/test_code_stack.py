import aws_cdk as core
import aws_cdk.assertions as assertions

from aws_cdk.assertions import Match
from code.code_stack import CodeStack


STACK = CodeStack(
    core.App(
        context={
            "logging": {"lambda_log_level": "INFO", "streamlit_log_level": "INFO"},
        }
    ),
    "code",
)


def test_s3_bucket_created():
    template = assertions.Template.from_stack(STACK)

    template.resource_count_is("AWS::S3::Bucket", 2)
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "BucketName": {
                "Fn::Join": [
                    "",
                    [Match.any_value(), "-sagemaker-pricing-", Match.any_value()],
                ]
            },
            "LoggingConfiguration": {
                "DestinationBucketName": Match.any_value(),
                "LogFilePrefix": "s3/",
            },
        },
    )
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "LoggingConfiguration": Match.absent(),
            "BucketEncryption": {
                "ServerSideEncryptionConfiguration": [
                    {"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}
                ]
            },
        },
    )
    template.all_resources_properties(
        "AWS::S3::Bucket",
        {
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            }
        },
    )


def test_kms_created():
    template = assertions.Template.from_stack(STACK)

    template.resource_count_is("AWS::KMS::Key", 1)
    template.has_resource_properties(
        "AWS::KMS::Alias",
        {"AliasName": {"Fn::Join": ["", ["alias/", Match.any_value(), "/genai_key"]]}},
    )


def test_knowledge_base_created():
    template = assertions.Template.from_stack(STACK)

    template.resource_count_is("AWS::KMS::Key", 1)
    template.resource_count_is("AWS::Bedrock::DataSource", 1)
    template.has_resource_properties(
        "AWS::Bedrock::KnowledgeBase",
        Match.object_like(
            {
                "KnowledgeBaseConfiguration": {
                    "Type": "MANAGED",
                    "ManagedKnowledgeBaseConfiguration": {
                        "EmbeddingModelType": "MANAGED",
                        "ServerSideEncryptionConfiguration": {
                            "KmsKeyArn": Match.any_value()
                        },
                    },
                }
            }
        ),
    )
    template.has_resource_properties(
        "AWS::Bedrock::DataSource",
        Match.object_like(
            {
                "DataSourceConfiguration": {
                    "Type": "MANAGED_KNOWLEDGE_BASE_CONNECTOR",
                    "ManagedKnowledgeBaseConnectorConfiguration": {
                        "ConnectorParameters": {
                            "type": "WEB",
                            "connectionConfiguration": {
                                "siteMapUrls": [
                                    "https://docs.aws.amazon.com/sagemaker/latest/dg/sitemap.xml"
                                ]
                            },
                        }
                    },
                }
            }
        ),
    )


def test_lambda_created():
    template = assertions.Template.from_stack(STACK)

    template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like(
            {
                "MemorySize": 2048,
                "PackageType": "Image",
                "Timeout": 900,
                "Architectures": ["arm64"],
                "FunctionName": {"Fn::Join": ["", [Match.any_value(), "-chat-lambda"]]},
            }
        ),
    )


def test_database_created():
    template = assertions.Template.from_stack(STACK)

    template.resource_count_is("AWS::Glue::Database", 1)
    template.resource_count_is("AWS::Glue::Crawler", 1)
    template.has_resource_properties(
        "AWS::Glue::Database",
        Match.object_like(
            {
                "DatabaseInput": {
                    "Name": {"Fn::Join": ["", [Match.any_value(), "-pricing-db"]]}
                }
            }
        ),
    )
    template.has_resource_properties(
        "AWS::Glue::Crawler",
        Match.object_like(
            {
                "Name": {
                    "Fn::Join": ["", [Match.any_value(), "-sagemaker-pricing-crawler"]]
                }
            }
        ),
    )


def test_streamlit_app_created():
    template = assertions.Template.from_stack(STACK)

    template.resource_count_is("AWS::ECS::Service", 1)
    template.resource_count_is("AWS::ECS::TaskDefinition", 1)
    template.resource_count_is("AWS::ElasticLoadBalancingV2::Listener", 1)
    template.has_resource_properties(
        "AWS::ECS::TaskDefinition",
        Match.object_like(
            {
                "ContainerDefinitions": [
                    {"PortMappings": [{"ContainerPort": 8501, "Protocol": "tcp"}]}
                ]
            }
        ),
    )
    template.has_resource_properties(
        "AWS::ElasticLoadBalancingV2::Listener",
        Match.object_like({"Port": 8080, "Protocol": "HTTP"}),
    )


def test_load_balancer_not_reachable_from_internet():
    template = assertions.Template.from_stack(STACK)

    template.all_resources_properties(
        "AWS::ElasticLoadBalancingV2::LoadBalancer", {"Scheme": "internal"}
    )
    open_ingress = Match.object_like({"CidrIp": "0.0.0.0/0"})
    template.resource_properties_count_is(
        "AWS::EC2::SecurityGroup",
        {"SecurityGroupIngress": Match.array_with([open_ingress])},
        0,
    )
    template.resource_properties_count_is(
        "AWS::EC2::SecurityGroupIngress", open_ingress, 0
    )


def test_no_role_uses_full_access_managed_policy():
    roles = assertions.Template.from_stack(STACK).find_resources("AWS::IAM::Role")

    assert "FullAccess" not in str(roles)


def test_lambda_cannot_modify_glue_catalog():
    policies = assertions.Template.from_stack(STACK).find_resources("AWS::IAM::Policy")
    glue_actions = {
        action
        for policy in policies.values()
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]
        for action in (
            [statement["Action"]]
            if isinstance(statement["Action"], str)
            else statement["Action"]
        )
        if action.startswith("glue:")
    }

    assert glue_actions
    assert all(action.startswith("glue:Get") for action in glue_actions)


def test_kms_key_policy_has_no_wildcard_principal():
    keys = assertions.Template.from_stack(STACK).find_resources("AWS::KMS::Key")
    (key,) = keys.values()

    for statement in key["Properties"]["KeyPolicy"]["Statement"]:
        assert statement["Principal"] not in ("*", {"AWS": "*"})
