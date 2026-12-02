#!/usr/bin/env python3
"""Resolve signed stable Linux releases without importing upstream build code."""
import base64
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.request
from urllib.parse import urlsplit

# Pinned from the updater configuration in desktop_v1.4.36 (the installed release).
PUBLIC_KEY = 'RWQKEYqniLTlCuroiESNyp4AyGPhw8wY8LeJM1Y8+HanuxL6uLQnp/Fo'
CDN = 'https://cdn.crabnebula.app'
FIELDS = {
    'pkgver': r'\d+\.\d+\.\d+',
    'pkgrel': r'\d+',
    '_asset_x86_64': r'[0-9A-HJKMNP-TV-Z]{26}',
    '_asset_aarch64': r'[0-9A-HJKMNP-TV-Z]{26}',
    'sha256sums': r"\('[a-f0-9]{64}'\)",
    'sha256sums_x86_64': r"\('[a-f0-9]{64}'\)",
    'sha256sums_aarch64': r"\('[a-f0-9]{64}'\)",
}


def fetch(url):
    # The CDN rejects the default Python user agent on some networks.
    return urllib.request.urlopen(urllib.request.Request(url, headers={
        'User-Agent': 'Mozilla/5.0 (compatible; anarlog-aur-updater)'}), timeout=120)


def metadata(recipe):
    values = {}
    for key, pattern in FIELDS.items():
        matches = re.findall(rf'^{key}=({pattern})$', recipe, re.M)
        if len(matches) != 1:
            raise ValueError(f'Invalid or duplicate {key}')
        values[key] = matches[0]
    return values


def validate_manifest(data):
    if not re.fullmatch(FIELDS['pkgver'], data['version']):
        raise ValueError('Invalid stable version')
    url = urlsplit(data['url'])
    if url.scheme != 'https' or url.netloc != 'cdn.crabnebula.app':
        raise ValueError('Unexpected release asset host')
    match = re.fullmatch(r'/asset/([0-9A-HJKMNP-TV-Z]{26})', url.path)
    if not match:
        raise ValueError('Invalid release asset ID')
    base64.b64decode(data['signature'], validate=True)
    return match[1]


def download(url, path):
    digest = hashlib.sha256()
    with fetch(url) as response, path.open('wb') as output:
        while chunk := response.read(1024 * 1024):
            digest.update(chunk)
            output.write(chunk)
    return digest.hexdigest()


def signed_checksum(data, arch, directory):
    asset = validate_manifest(data)
    path = directory / f'{arch}.deb'
    checksum = download(f'{CDN}/asset/{asset}', path)
    signature = path.with_suffix('.sig')
    signature.write_bytes(base64.b64decode(data['signature'], validate=True))
    subprocess.run(['minisign', '-Vm', str(path), '-x', str(signature), '-P', PUBLIC_KEY], check=True)
    control = directory / f'{arch}-control'
    subprocess.run(['dpkg-deb', '-e', str(path), str(control)], check=True)
    contents = (control / 'control').read_text()
    expected_arch = {'x86_64': 'amd64', 'aarch64': 'arm64'}[arch]
    for field, expected in [('Package', 'anarlog'), ('Version', data['version']), ('Architecture', expected_arch)]:
        if re.findall(rf'^{field}: (.+)$', contents, re.M) != [expected]:
            raise ValueError(f'Unexpected DEB {field}')
    return checksum


def update_recipe(current, values):
    old = metadata(current)
    before = tuple(map(int, old['pkgver'].split('.')))
    after = tuple(map(int, values['pkgver'].split('.')))
    if after < before:
        raise ValueError('Refusing a stable downgrade')
    if after == before:
        values['pkgrel'] = old['pkgrel']
        if values != old:
            raise ValueError('Release assets changed without a version bump')
    for key, value in values.items():
        if key not in FIELDS or not re.fullmatch(FIELDS[key], value):
            raise ValueError(f'Invalid metadata {key}')
        current = re.sub(rf'^{key}={FIELDS[key]}$', lambda _: key + '=' + value, current, flags=re.M)
    metadata(current)
    return current


def self_test():
    current = Path('PKGBUILD').read_text()
    old = metadata(current)
    future = dict(old, pkgver='99.0.0', pkgrel='1')
    assert metadata(update_recipe(current, future))['pkgver'] == '99.0.0'
    assert update_recipe(current, dict(old)) == current
    bad_values = [dict(old, pkgver='0.0.0'), dict(old, sha256sums_x86_64="('" + '0'*64 + "')"),
                  dict(future, pkgver='$(id)'), dict(future, _asset_x86_64='bad')]
    for bad in bad_values:
        try:
            update_recipe(current, bad)
        except ValueError:
            pass
        else:
            raise AssertionError('Accepted invalid release metadata')
    valid = dict(version='2.0.6', url=CDN + '/asset/01M8SPJ81VYQPYFVKD5DC8AZHT', signature='dGVzdA==')
    assert validate_manifest(valid) == '01M8SPJ81VYQPYFVKD5DC8AZHT'
    for url in ['http://cdn.crabnebula.app/asset/01M8SPJ81VYQPYFVKD5DC8AZHT',
                'https://cdn.crabnebula.app.evil.test/asset/01M8SPJ81VYQPYFVKD5DC8AZHT', CDN + '/asset/../../evil']:
        try:
            validate_manifest(dict(valid, url=url))
        except ValueError:
            pass
        else:
            raise AssertionError('Accepted unsafe asset URL')
    print('PASS stable version, asset host, downgrade and same-version mutation checks')


def main():
    if sys.argv[1:] == ['--self-test']:
        return self_test()
    if sys.argv[1:] == ['--verify-arm64']:
        values = metadata(Path('PKGBUILD').read_text())
        with tempfile.TemporaryDirectory() as tmp:
            actual = download(CDN + '/asset/' + values['_asset_aarch64'], Path(tmp) / 'arm64.deb')
        if actual != values['sha256sums_aarch64'][2:-2]:
            raise ValueError('ARM64 release checksum mismatch')
        print('PASS ARM64 release checksum')
        return
    manifests = {}
    for arch in ['x86_64', 'aarch64']:
        # Ask from 0.0.0 so up-to-date installations still validate immutable asset IDs.
        with fetch(f'{CDN}/update/fastrepl/anarlog/linux-{arch}-deb/0.0.0?channel=stable') as response:
            manifests[arch] = json.load(response)
        validate_manifest(manifests[arch])
    versions = {d['version'] for d in manifests.values()}
    if len(versions) != 1:
        raise ValueError('Stable release versions differ between architectures')
    path = Path('PKGBUILD')
    current = path.read_text()
    old = metadata(current)
    version = versions.pop()
    assets = {arch: validate_manifest(d) for arch, d in manifests.items()}
    if version == old['pkgver']:
        if any(asset != old['_asset_' + arch] for arch, asset in assets.items()):
            raise ValueError('Release assets changed without a version bump')
        print(f'Signed update feed: {version}; recipe already current')
        return
    values = dict(old, pkgver=version, pkgrel='1')
    update_recipe(current, values)  # Reject downgrades before downloads.
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        for arch, data in manifests.items():
            values['_asset_' + arch] = assets[arch]
            checksum = signed_checksum(data, arch, directory)
            values['sha256sums_' + arch] = "('" + checksum + "')"
        license_url = f'https://raw.githubusercontent.com/fastrepl/anarlog/desktop_v{version}/LICENSE'
        digest = download(license_url, directory / 'LICENSE')
        if digest != old['sha256sums'][2:-2]:
            raise ValueError('Upstream license changed; manual review required')
    updated = update_recipe(current, values)
    path.write_text(updated)
    Path('.SRCINFO').write_bytes(subprocess.check_output(['makepkg', '--printsrcinfo']))
    print(f'Verified signed stable release {version}; build must pass before publication')


if __name__ == '__main__':
    main()
