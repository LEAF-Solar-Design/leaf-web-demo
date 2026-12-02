"""Flagged, tenant-bound handoff to the single-attempt laptop video decoder."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import time
import uuid

import platform_link
from project_video_materials import VideoError, canonical, MAX_FRAME_BYTES, MAX_FRAMES, MAX_TOTAL_BYTES

SCHEMA = 'leaf.video-decode-job.v1'
_ERRORS = {'video_unavailable', 'video_changed', 'video_timeout', 'video_incomplete',
           'video_cleanup_failed', 'video_too_large'}
_RESULT_LIMIT = 8 * 1024 * 1024
_LOG = logging.getLogger(__name__)


def available():
    if os.environ.get('LEAF_VIDEO_DECODE_MODE') != 'remote' or not os.environ.get('LEAF_I01_DECODER_BUCKET'):
        return False
    try:
        return bool(platform_link.platform_db().get_database_url())
    except Exception:
        return False


def _jobs():
    platform_link._ensure_platform_package()
    from leaf_platform import canonical_jobs
    return canonical_jobs


def _store():
    import boto3
    from botocore.config import Config
    return boto3.client('s3', config=Config(connect_timeout=5, read_timeout=10,
                                          retries={'total_max_attempts': 1}))


def _provider(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except Exception:
        raise VideoError('video_unavailable') from None


def _result(store, bucket, context, recorded):
    response = _provider(store.get_object, Bucket=bucket, Key=context['result_key'])
    body = response['Body']
    try:
        payload = _provider(body.read, _RESULT_LIMIT + 1)
    finally:
        body.close()
    try:
        if len(payload) > _RESULT_LIMIT:
            raise ValueError()
        result = json.loads(payload)
        del payload
        for key, expected in (('request_sha256', context['request_sha256']),
                              ('identity', context['identity']),
                              ('video_sha256', context['material']['sha256']),
                              ('result_key', context['result_key'])):
            if result[key] != expected or recorded[key] != expected:
                raise ValueError()
        manifest = result['manifest']
        digest = hashlib.sha256(canonical(manifest)).hexdigest()
        if (digest != result['manifest_sha256'] or digest != recorded['manifest_sha256']
                or manifest != recorded['manifest']
                or any(manifest[key] != value for key, value in context['identity'].items())
                or manifest['original']['sha256'] != context['material']['sha256']
                or manifest['original']['material_id'] != context['material']['material_id']
                or manifest['original']['size_bytes'] != context['material']['byte_size']
                or manifest['transcripts'] != context['transcripts']):
            raise ValueError()
        images = result['images']
        if not 1 <= len(images) == len(recorded['images']) == len(manifest['frames']) <= MAX_FRAMES:
            raise ValueError()
        total = 0
        for image, evidence, frame in zip(images, recorded['images'], manifest['frames']):
            pixels = base64.b64decode(image['data'], validate=True)
            total += len(pixels)
            digest = hashlib.sha256(pixels).hexdigest()
            if (not 0 < len(pixels) <= MAX_FRAME_BYTES or total > MAX_TOTAL_BYTES
                    or image['frame_id'] != evidence['frame_id'] or image['frame_id'] != frame['frame_id']
                    or digest != evidence['sha256'] or digest != image['sha256'] or digest != frame['sha256']):
                raise ValueError()
            del pixels
            del image['sha256']
        return dict(manifest=manifest, manifest_sha256=result['manifest_sha256'], images=images)
    except (ValueError, TypeError, KeyError, IndexError):
        raise VideoError('video_changed') from None


def decode(raw, material, *, identity, transcripts, recheck, deadline):
    recheck()
    if (type(raw) is not bytes or not 0 < len(raw) <= 64 * 1024 * 1024
            or len(raw) != material.get('byte_size') or material.get('media_type') != 'video/quicktime'
            or hashlib.sha256(raw).hexdigest() != material.get('sha256')):
        raise VideoError('video_changed')
    if not available():
        raise VideoError('video_unavailable')
    start = time.monotonic()
    deadline = min(deadline, start + 90)
    if start >= deadline:
        raise VideoError('video_timeout')
    selected = {key: material[key] for key in ('material_id', 'sha256', 'byte_size', 'media_type')}
    digest = hashlib.sha256(canonical(dict(schema=SCHEMA, identity=identity, material=selected,
                                          transcripts=transcripts, nonce=str(uuid.uuid4())))).hexdigest()
    context = dict(schema=SCHEMA, request_sha256=digest, identity=identity, material=selected,
                   transcripts=transcripts, input_key=f'in/{digest}/1.mov', result_key=f'out/{digest}/1.json')
    store, jobs = _provider(_store), _provider(_jobs)
    bucket = os.environ['LEAF_I01_DECODER_BUCKET']
    recheck()
    _provider(store.put_object, Bucket=bucket, Key=context['input_key'], Body=raw,
              ContentType='video/quicktime', IfNoneMatch='*')
    job, succeeded = None, False
    try:
        recheck()
        job = _provider(jobs.reserve_video_decode_job, identity['organization_id'], identity['project_id'],
                        identity['tenant_id'], execution_context=context)
        while True:
            recheck()
            now = time.monotonic()
            if now >= deadline:
                raise VideoError('video_timeout')
            row = _provider(jobs.get_job_for_tenant, job['job_id'], identity['tenant_id'])
            recheck()
            if not row:
                raise VideoError('video_unavailable')
            status = row['status']
            if status == 'succeeded':
                result = _result(store, bucket, context, row['result'])
                recheck()
                if time.monotonic() >= deadline:
                    raise VideoError('video_timeout')
                succeeded = True
                return result
            if status == 'failed':
                error = row.get('error')
                code = error.get('code') if isinstance(error, dict) else None
                raise VideoError(code if isinstance(code, str) and code in _ERRORS else 'video_unavailable')
            if status not in {'queued', 'running'} or (status == 'queued' and now - start >= 30):
                raise VideoError('video_unavailable')
            time.sleep(min(1, max(0, deadline - time.monotonic())))
    finally:
        if not succeeded:
            if job is not None:
                try:
                    jobs.abandon_video_decode_job(job['job_id'], identity['tenant_id'])
                except Exception as exc:
                    _LOG.warning('%s', type(exc).__name__)
            try:
                store.delete_object(Bucket=bucket, Key=context['input_key'])
            except Exception as exc:
                _LOG.warning('%s', type(exc).__name__)
