#!/usr/bin/env python3
'''verify_sts.py - end-to-end check of OIDC-federated S3 access (STS) on SeaweedFS 4.55.

Flow: Keycloak token -> sts:AssumeRoleWithWebIdentity -> temporary credentials
      -> S3 put / get / list / delete against the SeaweedFS S3 gateway.

Env contract (operator recipe in tests/oidc/README.md):

  Required for a live run - all five:
    KEYCLOAK_TOKEN_URL    realm token endpoint, e.g.
                          https://<keycloak>/realms/UA/protocol/openid-connect/token
    KEYCLOAK_CLIENT_ID    the confidential client the S3 gateway is configured with
    STS_ROLE_ARN          e.g. arn:aws:iam::role/S3ReadWrite
    S3_ENDPOINT           e.g. https://seaweedfs-s3.<domain> or http://host:8333
    S3_BUCKET             bucket the mapped role is allowed to use

  One token source, highest priority first:
    KEYCLOAK_ID_TOKEN     a pre-minted ID token (no HTTP call is made)
    KEYCLOAK_USERNAME + KEYCLOAK_PASSWORD   password grant -> id_token
    KEYCLOAK_CLIENT_SECRET                  client_credentials -> id_token, else access_token

  Optional:
    KEYCLOAK_SCOPE         default: openid profile email groups
    STS_ENDPOINT           default: S3_ENDPOINT (SeaweedFS serves STS on the S3 port)
    STS_DURATION_SECONDS   default: whatever the gateway grants
    STS_ROLE_SESSION_NAME  default: seaweedfs-oidc-verify
    AWS_REGION             default: us-east-1
    S3_FORBIDDEN_BUCKET    if set, assert AccessDenied on it (negative policy test)
    S3_CA_BUNDLE           CA bundle for the S3 and STS endpoints. Wins over
                           S3_VERIFY_TLS - the private-CA path that keeps
                           verification ON. The recommended choice for a lab CA.
    S3_VERIFY_TLS=0        disable TLS verification for S3 and STS (explicit
                           opt-out, never the default; ignored when S3_CA_BUNDLE
                           is set)
    KEYCLOAK_VERIFY_TLS=0  disable TLS verification for the token endpoint
    KEYCLOAK_CA_BUNDLE     extra CA bundle for the token endpoint
    OIDC_VERIFY_TIMEOUT    seconds, default 30

Exit status: 0 when every check passed OR when the run was skipped (env not set,
boto3 missing); 1 when a check failed. That makes it safe to drop into CI.
No secret is printed: tokens are shown as sha256 fingerprints, keys are masked.
'''

from __future__ import annotations

import hashlib
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

TIMEOUT = float(os.environ.get('OIDC_VERIFY_TIMEOUT') or 30)

REQUIRED = (
    'KEYCLOAK_TOKEN_URL',
    'KEYCLOAK_CLIENT_ID',
    'STS_ROLE_ARN',
    'S3_ENDPOINT',
    'S3_BUCKET',
)
TOKEN_SOURCES = (
    'KEYCLOAK_ID_TOKEN',
    'KEYCLOAK_USERNAME + KEYCLOAK_PASSWORD',
    'KEYCLOAK_CLIENT_SECRET',
)

try:
    import boto3
    from botocore import UNSIGNED
    from botocore.config import Config
    from botocore.exceptions import ClientError
    BOTO_ERROR = None
except Exception as exc:  # pragma: no cover - only on a broken install
    boto3 = None
    UNSIGNED = None
    Config = None
    ClientError = Exception
    BOTO_ERROR = exc

# Code -> what the operator should actually check. Printed next to a failure.
HINTS = {
    'InvalidIdentityToken': 'the JWT was rejected before any role was considered - check issuer and jwksUri reachability from the gateway, audience vs clientId, token expiry, and that -iam.config really loaded',
    'InvalidToken': 'the JWT was rejected - check issuer and jwksUri reachability from the gateway',
    'AccessDenied': 'the JWT was accepted but no role or policy allowed the call - check the provider roleMapping claim and value, defaultRole, and the role policy S3 actions on this bucket',
    'SignatureDoesNotMatch': 'temporary credentials reached S3 but signing failed - usually the session token was dropped, or a proxy rewrote the Host header',
    'ExpiredToken': 'the STS session expired - raise sts.tokenDuration / sts.maxSessionLength',
    'NoSuchBucket': 'the bucket is missing or invisible to this role - create it with the static admin identity first',
    'InvalidAccessKeyId': 'S3 does not know the temporary access key - the STS response did not come from this gateway',
}


def sha_fp(value):
    '''Return a short, non-reversible fingerprint for a secret string.'''
    return hashlib.sha256(value.encode('utf-8')).hexdigest()[:12]


def mask(value):
    '''Show enough of an access key id to compare runs, never enough to reuse.'''
    if len(value) <= 8:
        return '*' * len(value)
    return value[:4] + '...' + value[-4:]


def error_code(exc):
    '''Pull the S3 / STS error code out of a botocore ClientError.'''
    response = getattr(exc, 'response', None) or {}
    return str(response.get('Error', {}).get('Code', ''))


def describe(exc):
    '''One line for the matrix: class, message, and an operator hint if known.'''
    code = error_code(exc)
    text = f'{exc.__class__.__name__}: {exc}'
    hint = HINTS.get(code)
    if hint:
        text += ' | hint: ' + hint
    return text


class Results:
    '''Collects PASS / FAIL / SKIP rows and prints the matrix.'''

    def __init__(self):
        self.rows = []

    def add(self, status, name, detail=''):
        self.rows.append((status, name, detail))
        print(f'{status:<4} {name:<13} {detail}')

    def ok(self, name, detail=''):
        self.add('PASS', name, detail)

    def skip(self, name, detail=''):
        self.add('SKIP', name, detail)

    def fail(self, name, detail=''):
        self.add('FAIL', name, detail)

    def summary(self):
        passed = sum(1 for row in self.rows if row[0] == 'PASS')
        failed = sum(1 for row in self.rows if row[0] == 'FAIL')
        skipped = sum(1 for row in self.rows if row[0] == 'SKIP')
        verdict = 'PASS' if failed == 0 else 'FAIL'
        print()
        print(f'RESULT: {verdict} ({passed} passed, {failed} failed, {skipped} skipped)')
        return 0 if failed == 0 else 1


def tls_context(prefix):
    '''SSL context for the endpoint family named by prefix (KEYCLOAK / S3).'''
    if os.environ.get(prefix + '_VERIFY_TLS', '1') == '0':
        # Lab endpoints on a private CA. Explicit opt-in, never the default.
        return ssl._create_unverified_context()
    return ssl.create_default_context(cafile=os.environ.get(prefix + '_CA_BUNDLE') or None)


def s3_verify():
    '''verify= argument for the boto3 S3/STS clients.

    S3_CA_BUNDLE (a PEM CA bundle path) wins, so a private-CA endpoint can be
    verified without disabling verification; otherwise the explicit
    S3_VERIFY_TLS=0 opt-out decides (verification stays ON by default).
    '''
    bundle = os.environ.get('S3_CA_BUNDLE')
    if bundle:
        return bundle
    return os.environ.get('S3_VERIFY_TLS', '1') != '0'


def post_form(url, form):
    '''POST an application/x-www-form-urlencoded body and parse the JSON reply.'''
    body = urllib.parse.urlencode(form).encode('utf-8')
    request = urllib.request.Request(
        url,
        data=body,
        method='POST',
        headers={
            'Content-Type': 'application/x-www-form-urlencoded',
            'Accept': 'application/json',
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT, context=tls_context('KEYCLOAK')) as response:
            return json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode('utf-8', 'replace')[:400]
        raise RuntimeError(f'token endpoint HTTP {exc.code}: {detail}')


def acquire_token():
    '''Return (token, kind, grant) from whichever source the environment provides.'''
    pre_minted = os.environ.get('KEYCLOAK_ID_TOKEN', '').strip()
    if pre_minted:
        return pre_minted, 'id_token', 'pre-minted'

    url = os.environ['KEYCLOAK_TOKEN_URL']
    client_id = os.environ['KEYCLOAK_CLIENT_ID']
    scope = os.environ.get('KEYCLOAK_SCOPE', 'openid profile email groups')
    secret = os.environ.get('KEYCLOAK_CLIENT_SECRET', '')
    username = os.environ.get('KEYCLOAK_USERNAME', '')
    password = os.environ.get('KEYCLOAK_PASSWORD', '')

    if username and password:
        form = {
            'grant_type': 'password',
            'client_id': client_id,
            'username': username,
            'password': password,
            'scope': scope,
        }
        if secret:
            form['client_secret'] = secret
        grant = 'password'
    elif secret:
        form = {
            'grant_type': 'client_credentials',
            'client_id': client_id,
            'client_secret': secret,
            'scope': scope,
        }
        grant = 'client_credentials'
    else:
        raise RuntimeError('no token source: set one of ' + ' | '.join(TOKEN_SOURCES))

    payload = post_form(url, form)
    if payload.get('id_token'):
        return payload['id_token'], 'id_token', grant
    if payload.get('access_token'):
        # client_credentials has no id_token in Keycloak; the access token is a JWT
        # from the same issuer and is what the gateway validates.
        return payload['access_token'], 'access_token', grant
    raise RuntimeError(f'token response carried neither id_token nor access_token (keys: {sorted(payload)})')


def assume_role(token, endpoint):
    '''Exchange a web identity token for temporary credentials at the gateway STS.'''
    client = boto3.client(
        'sts',
        endpoint_url=endpoint,
        region_name=os.environ.get('AWS_REGION', 'us-east-1'),
        verify=s3_verify(),
        config=Config(
            signature_version=UNSIGNED,
            retries={'max_attempts': 1},
            connect_timeout=TIMEOUT,
            read_timeout=TIMEOUT,
        ),
    )
    kwargs = {
        'RoleArn': os.environ['STS_ROLE_ARN'],
        'RoleSessionName': os.environ.get('STS_ROLE_SESSION_NAME', 'seaweedfs-oidc-verify'),
        'WebIdentityToken': token,
    }
    duration = os.environ.get('STS_DURATION_SECONDS')
    if duration:
        kwargs['DurationSeconds'] = int(duration)
    response = client.assume_role_with_web_identity(**kwargs)
    return response['Credentials']


def build_s3_client(credentials):
    '''Path-style SigV4 client on the temporary credentials.'''
    return boto3.client(
        's3',
        endpoint_url=os.environ['S3_ENDPOINT'],
        region_name=os.environ.get('AWS_REGION', 'us-east-1'),
        aws_access_key_id=credentials['AccessKeyId'],
        aws_secret_access_key=credentials['SecretAccessKey'],
        aws_session_token=credentials['SessionToken'],
        verify=s3_verify(),
        config=Config(
            signature_version='s3v4',
            s3={'addressing_style': 'path'},
            retries={'max_attempts': 1},
            connect_timeout=TIMEOUT,
            read_timeout=TIMEOUT,
        ),
    )

def run_s3_checks(s3, bucket, results):
    '''put / get / list / delete / gone on a unique key under the test bucket.'''
    key = f'oidc-verify/{uuid.uuid4().hex}.txt'
    payload = (f'seaweedfs oidc sts verification {key}\n').encode()

    try:
        s3.put_object(Bucket=bucket, Key=key, Body=payload, ContentType='text/plain')
        results.ok('put', f'put_object s3://{bucket}/{key} ({len(payload)} bytes)')
    except Exception as exc:
        results.fail('put', describe(exc))
        return

    try:
        body = s3.get_object(Bucket=bucket, Key=key)['Body'].read()
        if body == payload:
            results.ok('get', f'get_object returned the {len(body)} bytes that were written')
        else:
            results.fail('get', f'byte mismatch: wrote {len(payload)}, read {len(body)}')
    except Exception as exc:
        results.fail('get', describe(exc))

    try:
        listing = s3.list_objects_v2(Bucket=bucket, Prefix=key)
        keys = [item['Key'] for item in listing.get('Contents', [])]
        if key in keys:
            results.ok('list', f'list_objects_v2 returned the object ({len(keys)} under the prefix)')
        else:
            results.fail('list', 'list_objects_v2 did not return the object just written')
    except Exception as exc:
        results.fail('list', describe(exc))

    try:
        s3.delete_object(Bucket=bucket, Key=key)
        results.ok('delete', 'delete_object accepted')
    except Exception as exc:
        results.fail('delete', describe(exc))
        return

    try:
        s3.head_object(Bucket=bucket, Key=key)
        results.fail('gone', 'head_object still succeeds after delete')
    except ClientError as exc:
        code = error_code(exc)
        if code in ('404', 'NoSuchKey', 'NotFound'):
            results.ok('gone', f'head_object reports {code} after delete, as expected')
        else:
            results.fail('gone', f'unexpected error after delete: {code}')
    except Exception as exc:
        results.fail('gone', describe(exc))


def run_negative_check(s3, results):
    '''Optional: prove the role is NOT wider than intended.'''
    bucket = os.environ.get('S3_FORBIDDEN_BUCKET')
    if not bucket:
        results.skip('deny', 'S3_FORBIDDEN_BUCKET not set')
        return
    try:
        s3.list_objects_v2(Bucket=bucket, MaxKeys=1)
        results.fail('deny', f'list on {bucket} unexpectedly succeeded - the role is wider than intended')
    except ClientError as exc:
        code = error_code(exc)
        if code in ('AccessDenied', '403'):
            results.ok('deny', f'list on {bucket} correctly denied ({code})')
        else:
            results.fail('deny', f'list on {bucket} failed with {code}, expected AccessDenied')
    except Exception as exc:
        results.fail('deny', describe(exc))


def main():
    missing = [name for name in REQUIRED if not os.environ.get(name)]
    if missing:
        print('SKIP: env not set - missing ' + ', '.join(missing))
        print('      required          : ' + ', '.join(REQUIRED))
        print('      plus one of       : ' + ' | '.join(TOKEN_SOURCES))
        print('      see tests/oidc/README.md; exiting 0 so this can live in CI.')
        return 0

    if BOTO_ERROR is not None:
        print(f'SKIP: boto3 / botocore not importable ({BOTO_ERROR})')
        return 0

    results = Results()
    s3_endpoint = os.environ['S3_ENDPOINT']
    sts_endpoint = os.environ.get('STS_ENDPOINT') or s3_endpoint
    bucket = os.environ['S3_BUCKET']
    print('=== SeaweedFS OIDC -> STS -> S3 verification ===')
    print('s3 endpoint  : ' + s3_endpoint)
    print('sts endpoint : ' + sts_endpoint)
    print('bucket       : ' + bucket)
    print('role arn     : ' + os.environ['STS_ROLE_ARN'])
    print()

    try:
        token, kind, grant = acquire_token()
        results.ok('token', f'{kind} via {grant}, {len(token)} bytes, sha256={sha_fp(token)}')
    except Exception as exc:
        results.fail('token', describe(exc))
        return results.summary()

    try:
        credentials = assume_role(token, sts_endpoint)
        access_key = mask(credentials['AccessKeyId'])
        expiry = credentials.get('Expiration')
        results.ok('sts', f'AssumeRoleWithWebIdentity -> {access_key}, expires {expiry}')
    except Exception as exc:
        results.fail('sts', describe(exc))
        for name in ('put', 'get', 'list', 'delete', 'gone', 'deny'):
            results.skip(name, 'blocked: no temporary credentials')
        return results.summary()

    try:
        s3 = build_s3_client(credentials)
    except Exception as exc:
        results.fail('client', describe(exc))
        return results.summary()

    run_s3_checks(s3, bucket, results)
    run_negative_check(s3, results)
    return results.summary()


if __name__ == '__main__':
    sys.exit(main())
