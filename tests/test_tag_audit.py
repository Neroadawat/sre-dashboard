"""Uses botocore's Stubber: fake AWS responses, no account or network needed."""
import boto3
from botocore.stub import Stubber

import tag_audit

FULL_TAGS = [{"Key": "Owner", "Value": "adawat"}, {"Key": "Project", "Value": "ropa"}, {"Key": "Environment", "Value": "dev"}]


def client(service):
    return boto3.client(service, region_name="ap-southeast-1", aws_access_key_id="x", aws_secret_access_key="x")


def test_instances_missing_tags_are_reported_and_terminated_ignored():
    ec2 = client("ec2")
    with Stubber(ec2) as stub:
        stub.add_response("describe_instances", {"Reservations": [{"Instances": [
            {"InstanceId": "i-tagged", "State": {"Name": "running"}, "Tags": FULL_TAGS},
            {"InstanceId": "i-partial", "State": {"Name": "stopped"}, "Tags": [{"Key": "Owner", "Value": "a"}]},
            {"InstanceId": "i-none", "State": {"Name": "running"}},
            {"InstanceId": "i-gone", "State": {"Name": "terminated"}},
        ]}]})
        findings = tag_audit.audit_instances(ec2, "ap-southeast-1")
    assert [(f["resource_id"], f["detail"]) for f in findings] == [
        ("i-partial", "Project,Environment"), ("i-none", "Owner,Project,Environment")]


def test_idle_volumes_and_unassociated_eips_are_cost_findings():
    ec2 = client("ec2")
    with Stubber(ec2) as stub:
        stub.add_response("describe_volumes", {"Volumes": [{"VolumeId": "vol-1", "Size": 8, "VolumeType": "gp3"}]},
                          {"Filters": [{"Name": "status", "Values": ["available"]}]})
        stub.add_response("describe_addresses", {"Addresses": [
            {"PublicIp": "203.0.113.1", "AllocationId": "eipalloc-idle"},
            {"PublicIp": "203.0.113.2", "AllocationId": "eipalloc-used", "AssociationId": "eipassoc-1"}]})
        findings = tag_audit.audit_idle_cost(ec2, "ap-southeast-1")
    assert [(f["finding"], f["resource_id"]) for f in findings] == [
        ("unattached-volume", "vol-1"), ("unassociated-eip", "eipalloc-idle")]


def test_buckets_without_tag_set_and_unreadable_tags():
    s3 = client("s3")
    with Stubber(s3) as stub:
        stub.add_response("list_buckets", {"Buckets": [{"Name": "tagged"}, {"Name": "untagged"}, {"Name": "locked"}]})
        stub.add_response("get_bucket_tagging", {"TagSet": FULL_TAGS}, {"Bucket": "tagged"})
        stub.add_client_error("get_bucket_tagging", "NoSuchTagSet", expected_params={"Bucket": "untagged"})
        stub.add_client_error("get_bucket_tagging", "AccessDenied", expected_params={"Bucket": "locked"})
        findings = tag_audit.audit_buckets(s3)
    assert [(f["resource_id"], f["finding"]) for f in findings] == [
        ("untagged", "missing-tags"), ("locked", "could-not-read-tags")]
