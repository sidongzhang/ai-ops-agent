"""Counterparty v2 fixtures, isolated receipt/read flow; no production writes/AI."""
import copy
import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlmodel import select

from tests.test_external_reports import db as db, client
from app.models.external_reports import ExternalReport
from app.models.tokens import SystemToken
from app.schemas.openapi import OpenProductionReportIn
from app.services import external_reports as reports

EXAMPLE = Path(__file__).resolve().parents[2] / 'docs/production-v2/examples/daily.example.json'


def native():
    raw = json.loads(EXAMPLE.read_text())
    raw['system_code'] = 'h1'
    return raw


def read_enabled(db):
    token = db.get(SystemToken, 1)
    token.scopes = ['report:submit', 'report:read']
    db.add(token); db.commit()


def test_native_document_example_is_preserved_and_receipted(db, monkeypatch):
    from app.services import message_processing
    monkeypatch.setattr(message_processing, 'enqueue_message_processing', lambda *_: pytest.fail('no automatic model'))
    read_enabled(db)
    c = client(db)
    raw = native()
    response = c.post('/openapi/v1/production/daily', json=raw)
    assert response.status_code == 201, response.text
    msg = response.json()
    receipt = msg['related']['receipt']
    assert receipt['status'] == 'accepted' and receipt['message_id'] == msg['id']
    assert receipt['automatic_analysis'] is False and receipt['business_data_verified'] is False
    assert receipt['window_end'] == '2026-10-29T12:00:00Z'
    assert msg['summary'] == '' and msg['related']['context']['window_start'] == raw['window']['start']
    report = db.get(ExternalReport, receipt['external_report_id'])
    for key in ['schema_version', 'system_code', 'environment', 'report_type', 'generated_at', 'window', 'data']:
        assert report.payload[key] == raw[key]
    assert 'example_only' in ' '.join(report.warnings) and 'snapshot_at' in ' '.join(report.warnings)
    assert c.get('/openapi/v1/production/receipts/' + raw['request_id']).json() == receipt
    detail = c.get('/systems/1/reports', params={'report_id': report.id, 'data_path': '/tcats'}).json()
    assert detail['data'][0]['ra_deg'] == 70.71 and detail['data'][0]['data_origin'] == 'MOCK'
    assert detail['report']['status_basis'] == 'AT_SNAPSHOT'
    repeated = c.post('/openapi/v1/production/daily', json=raw)
    assert repeated.status_code == 201 and repeated.json()['related']['receipt'] == receipt
    assert len(db.exec(select(ExternalReport)).all()) == 1


def test_v2_metadata_is_part_of_immutable_content_and_revision(db):
    c = client(db); raw = native()
    first = c.post('/openapi/v1/production/daily', json=raw).json()
    changed = copy.deepcopy(raw); changed['environment'] = 'PROD'
    assert c.post('/openapi/v1/production/daily', json=changed).status_code == 409
    changed['request_id'] = 'correction-2'; changed['supersedes'] = raw['request_id']
    changed['data']['process_counts']['active_in_window'] = 3
    assert c.post('/openapi/v1/production/daily', json=changed).status_code == 201
    listing = c.get('/systems/1/reports').json()
    assert len(listing['reports']) == 1 and listing['reports'][0]['request_id'] == 'correction-2'
    assert listing['reports'][0]['supersedes_id'] == first['related']['external_report_id']


@pytest.mark.parametrize(('field', 'value'), [
    ('schema_version', 'production-daily.v9'), ('environment', ''), ('report_type', 'WEEKLY'),
    ('generated_at', '2026-10-29T20:00:05'), ('window', {}), ('context', {'complete': False}),
    ('context', {'window_end': '2026-10-30T20:00:00+08:00'}), ('unknown_top', 'must not disappear'),
    ('schema_version', []),
])
def test_v2_invalid_or_conflicting_metadata_rejected(db, field, value):
    raw = native(); raw[field] = value
    assert client(db).post('/openapi/v1/production/daily', json=raw).status_code == 422
    assert not db.exec(select(ExternalReport)).all()


@pytest.mark.parametrize('change', ['timezone', 'interval', 'basis', 'reverse', 'truncated', 'snapshot', 'issues', 'quality'])
def test_bad_time_or_quality_cannot_be_accepted(db, change):
    raw = native(); quality = raw['data']['data_quality']
    if change == 'timezone': raw['window']['timezone'] = 'Imaginary/Zone'
    if change == 'interval': raw['window']['interval'] = '[start,end]'
    if change == 'basis': raw['window']['status_basis'] = 'AT_WINDOW_END'
    if change == 'reverse': raw['window']['start'] = raw['window']['end']
    if change == 'truncated': quality['truncated'] = True
    if change == 'snapshot': quality['snapshot_at'] = '2026-10-29T20:00:03'
    if change == 'issues': quality['issues'] = 'not a list'
    if change == 'quality': raw['data'].pop('data_quality')
    assert client(db).post('/openapi/v1/production/daily', json=raw).status_code == 422


def test_auth_system_and_route_type_are_not_taken_from_body(db):
    c = client(db); raw = native()
    raw['system_code'] = 'another-system'
    assert c.post('/openapi/v1/production/daily', json=raw).status_code == 403
    raw['system_code'] = 'h1'
    assert c.post('/openapi/v1/production/weekly', json=raw).status_code == 422
    raw.update(schema_version='production-weekly.v2', report_type='WEEKLY')
    assert c.post('/openapi/v1/production/weekly', json=raw).status_code == 201


def test_unknown_not_zero_and_quality_warning_are_readable(db):
    c = client(db); raw = native()
    raw['data']['process_counts']['active_in_window'] = None
    raw['data']['process_counts']['started_in_window'] = 0
    raw['data']['incidents'] = None
    raw['data']['data_quality'].update(complete=False, issues=[{'code': 'QUERY_FAILED', 'path': '/incidents'}])
    response = c.post('/openapi/v1/production/daily', json=raw)
    assert response.status_code == 201
    report_id = response.json()['related']['external_report_id']
    result = reports.query(db, 1, 1, report_id=report_id, data_path='/process_counts')
    assert result['data']['active_in_window'] is None and result['data']['started_in_window'] == 0
    quality = reports.query(db, 1, 1, report_id=report_id, data_path='/data_quality')
    assert quality['data']['complete'] is False
    assert any('质量问题' in warning for warning in quality['report']['warnings'])


def test_receipt_is_scoped_and_does_not_require_business_data_download(db):
    c = client(db); raw = native()
    c.post('/openapi/v1/production/daily', json=raw)
    assert c.get('/openapi/v1/production/receipts/' + raw['request_id']).status_code == 403
    read_enabled(db)
    assert c.get('/openapi/v1/production/receipts/missing').status_code == 404
    with pytest.raises(LookupError):
        reports.get_receipt(db, 2, 2, raw['request_id'])
    receipt = c.get('/openapi/v1/production/receipts/' + raw['request_id']).json()
    assert 'data' not in receipt and 'content' not in receipt


def test_v2_snapshot_arrays_cannot_be_naively_aggregated(db):
    raw = native()
    raw['context'] = {'dataset_contracts': {'/processes': {'schema': 'process', 'version': '1',
        'complete': True, 'record_id_field': 'process_instance_id', 'time_field': 'started_at'}}}
    c = client(db); assert c.post('/openapi/v1/production/daily', json=raw).status_code == 201
    with pytest.raises(ValueError, match='快照集合'):
        reports.aggregate(db, 1, 1, kind='daily_report', date_from=raw['window']['start'],
            date_to=raw['window']['end'], path='/processes', operation='count')


def test_all_v2_time_strings_require_zone_before_storage():
    raw = native(); raw['generated_at'] = '2026-10-29T20:00:05'
    with pytest.raises(ValidationError):
        OpenProductionReportIn.model_validate(raw)


def test_native_wire_limit_does_not_count_derived_metadata_twice(db):
    from app.core.report_limits import MAX_REPORT_BYTES
    c = client(db); raw = native(); raw['body'] = ''
    overhead = len(json.dumps(raw, ensure_ascii=False, separators=(',', ':')).encode())
    raw['body'] = 'x' * (MAX_REPORT_BYTES - overhead)
    encoded = json.dumps(raw, ensure_ascii=False, separators=(',', ':')).encode()
    assert len(encoded) == MAX_REPORT_BYTES
    assert c.post('/openapi/v1/production/daily', content=encoded, headers={'Content-Type': 'application/json'}).status_code == 201
    assert c.post('/openapi/v1/production/daily', content=encoded + b' ').status_code == 413
