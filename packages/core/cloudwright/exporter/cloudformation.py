"""CloudFormation YAML exporter for ArchSpec. AWS components only."""

from __future__ import annotations

import itertools
import re
from typing import TYPE_CHECKING, Any

import yaml

from cloudwright.errors import SpecValueError
from cloudwright.exporter.text import db_identifier
from cloudwright.providers import vm_count
from cloudwright.providers.aws import ec2_instance_type, rds_instance_class, rds_storage_gb

if TYPE_CHECKING:
    from cloudwright.spec import ArchSpec, Component

_CFN_TYPES: dict[str, str] = {
    "ec2": "AWS::EC2::Instance",
    "rds": "AWS::RDS::DBInstance",
    "s3": "AWS::S3::Bucket",
    "alb": "AWS::ElasticLoadBalancingV2::LoadBalancer",
    "nlb": "AWS::ElasticLoadBalancingV2::LoadBalancer",
    "cloudfront": "AWS::CloudFront::Distribution",
    "lambda": "AWS::Lambda::Function",
    "elasticache": "AWS::ElastiCache::CacheCluster",
    "dynamodb": "AWS::DynamoDB::Table",
    "sqs": "AWS::SQS::Queue",
    "sns": "AWS::SNS::Topic",
    "waf": "AWS::WAFv2::WebACL",
    "route53": "AWS::Route53::HostedZone",
    "api_gateway": "AWS::ApiGateway::RestApi",
    "ecs": "AWS::ECS::Cluster",
    "eks": "AWS::EKS::Cluster",
    "cognito": "AWS::Cognito::UserPool",
}
# https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/cloudformation-limits.html
_MAX_RESOURCES = 500
_MAX_BYTES = 1_000_000
_TOO_LARGE = (
    f"A CloudFormation template holds at most {_MAX_RESOURCES} resources and 1 MB. "
    "Lower the VM counts or shorten the texts, or export the design to Terraform."
)


def _to_pascal(s: str) -> str:
    """Convert snake_case or kebab-case id to PascalCase for CFN resource names."""
    return re.sub(r"[^a-zA-Z0-9]", " ", s).title().replace(" ", "")


def _resource_keys(components: list["Component"]) -> list[str]:
    """One logical id for each component. If ids share a name, the last one keeps it and the others get a number.

    Older exports held only the last one, so an existing stack has that component under the name.
    """
    names = [_to_pascal(c.id) or "Component" for c in components]
    taken, used, keys = set(names), set(), []
    for name in reversed(names):
        key, number = name, 2
        if name in used:
            while (key := f"{name}{number}") in taken:
                number += 1
        used.add(name)
        taken.add(key)
        keys.append(key)
    return keys[::-1]


def _build_properties(c: "Component", components: list["Component"]) -> dict[str, Any]:
    svc = c.service
    cfg = c.config
    tags = [{"Key": "Name", "Value": c.label}]

    if svc == "ec2":
        return {
            "InstanceType": ec2_instance_type(cfg),
            "ImageId": "ami-0c55b159cbfafe1f0",
            "Tags": tags,
        }

    if svc == "rds":
        return {
            "DBInstanceIdentifier": db_identifier(c, components, lower=False),
            "DBInstanceClass": rds_instance_class(cfg),
            "Engine": cfg.get("engine", "mysql"),
            "AllocatedStorage": str(rds_storage_gb(cfg)),
            "MasterUsername": {"Ref": "DBUsername"},
            "MasterUserPassword": {"Ref": "DBPassword"},
            "Tags": tags,
        }

    if svc == "s3":
        return {
            "BucketName": c.id.replace("_", "-"),
            "Tags": tags,
        }

    if svc in ("alb", "nlb"):
        return {
            "Name": c.id.replace("_", "-"),
            "Type": "application" if svc == "alb" else "network",
            "Scheme": "internet-facing",
            "Tags": tags,
        }

    if svc == "cloudfront":
        return {
            "DistributionConfig": {
                "Enabled": True,
                "Origins": [
                    {
                        "DomainName": "origin.example.com",
                        "Id": f"{c.id}-origin",
                        "CustomOriginConfig": {"HTTPPort": 80, "OriginProtocolPolicy": "http-only"},
                    }
                ],
                "DefaultCacheBehavior": {
                    "TargetOriginId": f"{c.id}-origin",
                    "ViewerProtocolPolicy": "redirect-to-https",
                    "ForwardedValues": {"QueryString": False, "Cookies": {"Forward": "none"}},
                },
            }
        }

    if svc == "lambda":
        return {
            "FunctionName": c.id,
            "Runtime": cfg.get("runtime", "python3.11"),
            "Handler": "index.handler",
            "Role": {"Fn::Sub": "arn:aws:iam::${AWS::AccountId}:role/lambda-role"},
            "Code": {"ZipFile": "def handler(event, context): pass"},
            "Tags": tags,
        }

    if svc == "elasticache":
        return {
            "ClusterName": c.id.replace("_", "-"),
            "Engine": cfg.get("engine", "redis"),
            "CacheNodeType": cfg.get("node_type", "cache.t3.medium"),
            "NumCacheNodes": cfg.get("num_cache_nodes", 1),
        }

    if svc == "dynamodb":
        return {
            "TableName": c.id,
            "BillingMode": cfg.get("billing_mode", "PAY_PER_REQUEST"),
            "AttributeDefinitions": [{"AttributeName": cfg.get("hash_key", "id"), "AttributeType": "S"}],
            "KeySchema": [{"AttributeName": cfg.get("hash_key", "id"), "KeyType": "HASH"}],
            "Tags": tags,
        }

    if svc == "sqs":
        return {
            "QueueName": c.id.replace("_", "-"),
            "Tags": tags,
        }

    if svc == "sns":
        return {
            "TopicName": c.id.replace("_", "-"),
            "Tags": tags,
        }

    if svc == "waf":
        return {
            "Name": c.id,
            "Scope": "REGIONAL",
            "DefaultAction": {"Allow": {}},
            "VisibilityConfig": {
                "SampledRequestsEnabled": True,
                "CloudWatchMetricsEnabled": True,
                "MetricName": c.id,
            },
            "Rules": [],
            "Tags": tags,
        }

    if svc == "route53":
        return {
            "Name": cfg.get("domain", "example.com"),
        }

    if svc == "api_gateway":
        return {
            "Name": c.label,
            "Tags": {t["Key"]: t["Value"] for t in tags},
        }

    if svc == "ecs":
        return {
            "ClusterName": c.id.replace("_", "-"),
            "Tags": tags,
        }

    if svc == "eks":
        return {
            "Name": c.id.replace("_", "-"),
            "RoleArn": {"Fn::Sub": "arn:aws:iam::${AWS::AccountId}:role/eks-role"},
            "ResourcesVpcConfig": {"SubnetIds": [], "SecurityGroupIds": []},
            "Tags": tags,
        }

    if svc == "cognito":
        return {
            "UserPoolName": c.id.replace("_", "-"),
            "UserPoolTags": {t["Key"]: t["Value"] for t in tags},
        }

    return {}


def render(spec: "ArchSpec") -> str:
    aws_components = [c for c in spec.components if c.provider.lower() == "aws"]

    resources: dict[str, Any] = {}
    supported = [c for c in aws_components if c.service in _CFN_TYPES]
    counts = [vm_count(c.config) if c.service == "ec2" else 1 for c in supported]
    if supported and not sum(counts):
        raise SpecValueError(
            "A CloudFormation template needs a resource. This design gives it only VMs with a count of zero."
        )
    keys = _resource_keys(supported)
    # Each copy of a VM repeats its name and label, so check the size before the copies fill the memory.
    sizes = (len(f"{key}{_build_properties(c, supported)}") for key, c in zip(keys, supported))
    copied = sum(n * size for n, size in zip(counts, sizes) if n > 1)
    if sum(counts) > _MAX_RESOURCES or copied > _MAX_BYTES:
        raise SpecValueError(_TOO_LARGE)
    for key, count, c in zip(keys, counts, supported):
        # The first machine keeps the key of the component, so an existing stack keeps that machine.
        replicas = (name for number in itertools.count(2) if (name := f"{key}Replica{number}") not in keys)
        for resource_id in itertools.islice(itertools.chain([key], replicas), count):
            resources[resource_id] = {
                "Type": _CFN_TYPES[c.service],
                "Properties": _build_properties(c, spec.components),
            }

    template: dict[str, Any] = {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": f"{spec.name} - Designed with Cloudwright (https://github.com/xmpuspus/cloudwright)",
        "Parameters": {
            "Environment": {
                "Type": "String",
                "Default": "production",
            },
            "DBUsername": {
                "Type": "String",
                "Description": "Database master username",
                "Default": "dbadmin",
            },
            "DBPassword": {
                "Type": "String",
                "NoEcho": True,
                "Description": "Database master password",
            },
        },
        "Resources": resources,
        "Outputs": {
            "ArchitectureName": {
                "Value": spec.name,
            }
        },
    }

    text = yaml.dump(template, default_flow_style=False, sort_keys=False, allow_unicode=True)
    if len(text.encode("utf-8", "replace")) > _MAX_BYTES:
        raise SpecValueError(_TOO_LARGE)
    return text
