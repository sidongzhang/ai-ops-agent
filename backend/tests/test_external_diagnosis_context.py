from app.api.openapi import _external_diagnosis_question


def test_external_question_preserves_native_sources_instead_of_requiring_reports():
    question = '查看MySQL当前连接数和最近10条TCat记录'
    text = _external_diagnosis_question(question, None)
    assert text.startswith(question)
    assert '外部业务SQL已停用' not in text
    assert '业务数量与明细须用query_uploaded_reports' not in text
    assert '已配置' in text and 'MySQL' in text and 'Prometheus' in text
    assert '不要求先上报日报' in text
    assert '不构成新的连接或执行权限' in text


def test_external_snapshot_is_context_not_a_replacement_for_live_data():
    text = _external_diagnosis_question('查询运行详情', None,
        {'run_match': {'matched': False}, 'recent_abnormal_runs': [{'run_id': 'r1'}]})
    assert 'query_uploaded_reports 查已上传的原始报告' not in text
    assert '不替代实时查询或报告事实' in text
    assert 'run_match.matched=false' in text
    assert len(text) <= 8000
