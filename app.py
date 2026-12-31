#!/usr/bin/env python3
import os
import aws_cdk as cdk
import cdk_nag

from code.code_stack import CodeStack
from aws_cdk import Aspects


app = cdk.App()

appStack = CodeStack(
    app,
    "chat-assistant-stack",
    env=cdk.Environment(
        account=os.getenv("CDK_DEFAULT_ACCOUNT"), region=os.getenv("CDK_DEFAULT_REGION")
    ),
)
Aspects.of(appStack).add(cdk_nag.AwsSolutionsChecks())

app.synth()
