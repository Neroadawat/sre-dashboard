"""Read-only AWS audit: resources missing required tags, plus resources that cost
money while doing nothing (unattached EBS volumes, unassociated Elastic IPs).

Run locally with your own credentials, e.g.:
    python tag_audit.py --profile my-sso-profile --regions ap-southeast-1
Output: a CSV of findings and a one-line summary. Nothing is changed in AWS.
Required IAM permissions are listed in iam-readonly-policy.json.
"""
import argparse
import csv
import sys

import boto3
from botocore.exceptions import ClientError

REQUIRED_TAGS = ("Owner", "Project", "Environment")
FIELDS = ("region", "resource_type", "resource_id", "finding", "detail")


def tags_of(tag_list):
    return {t["Key"]: t["Value"] for t in tag_list or []}


def missing(tags):
    return [key for key in REQUIRED_TAGS if not tags.get(key)]


def audit_instances(ec2, region):
    findings = []
    for page in ec2.get_paginator("describe_instances").paginate():
        for reservation in page["Reservations"]:
            for instance in reservation["Instances"]:
                if instance["State"]["Name"] == "terminated":
                    continue
                gaps = missing(tags_of(instance.get("Tags")))
                if gaps:
                    findings.append(dict(region=region, resource_type="ec2-instance", resource_id=instance["InstanceId"],
                                         finding="missing-tags", detail=",".join(gaps)))
    return findings


def audit_idle_cost(ec2, region):
    findings = []
    volumes = ec2.get_paginator("describe_volumes").paginate(Filters=[{"Name": "status", "Values": ["available"]}])
    for page in volumes:
        for volume in page["Volumes"]:  # "available" = not attached to any instance, still billed
            findings.append(dict(region=region, resource_type="ebs-volume", resource_id=volume["VolumeId"],
                                 finding="unattached-volume", detail=f"{volume['Size']} GiB {volume['VolumeType']}"))
    for address in ec2.describe_addresses()["Addresses"]:
        if "AssociationId" not in address:  # an idle Elastic IP is billed hourly
            findings.append(dict(region=region, resource_type="elastic-ip", resource_id=address.get("AllocationId", address["PublicIp"]),
                                 finding="unassociated-eip", detail=""))
    return findings


def audit_buckets(s3):
    findings = []
    for bucket in s3.list_buckets()["Buckets"]:
        name = bucket["Name"]
        try:
            tags = tags_of(s3.get_bucket_tagging(Bucket=name)["TagSet"])
        except ClientError as error:
            if error.response["Error"]["Code"] != "NoSuchTagSet":
                findings.append(dict(region="global", resource_type="s3-bucket", resource_id=name,
                                     finding="could-not-read-tags", detail=error.response["Error"]["Code"]))
                continue
            tags = {}
        gaps = missing(tags)
        if gaps:
            findings.append(dict(region="global", resource_type="s3-bucket", resource_id=name,
                                 finding="missing-tags", detail=",".join(gaps)))
    return findings


def run(session, regions):
    findings = audit_buckets(session.client("s3"))
    for region in regions:
        ec2 = session.client("ec2", region_name=region)
        findings += audit_instances(ec2, region) + audit_idle_cost(ec2, region)
    return findings


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--profile", help="AWS profile name (default: standard credential chain)")
    parser.add_argument("--regions", nargs="*", help="regions to scan (default: every region enabled for the account)")
    parser.add_argument("--out", default="tag-audit.csv")
    parser.add_argument("--fail-on-findings", action="store_true", help="exit 1 if anything is found (for CI)")
    args = parser.parse_args(argv)

    session = boto3.Session(profile_name=args.profile)
    regions = args.regions or [r["RegionName"] for r in session.client("ec2", region_name="us-east-1").describe_regions()["Regions"]]
    findings = run(session, regions)

    with open(args.out, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(findings)

    by_kind = {}
    for f in findings:
        by_kind[f["finding"]] = by_kind.get(f["finding"], 0) + 1
    print(f"Scanned S3 + {len(regions)} region(s): {len(findings)} finding(s) {by_kind or ''} -> {args.out}")
    return 1 if findings and args.fail_on_findings else 0


if __name__ == "__main__":
    sys.exit(main())
