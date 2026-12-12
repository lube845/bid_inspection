"""P2 E2：results_service 拆分后的导入与统一外观一致性。"""

from app.services import (
    excel_export,
    results_service,
    review_service,
    task_diff_service,
)


def test_results_service_reexports_split_entrypoints():
    """旧导入路径（路由 / docx / 测试）必须继续指向拆分后的同一实现。"""
    assert results_service.export_excel is excel_export.export_excel
    assert results_service._forensics_detail is excel_export._forensics_detail
    assert results_service._format_display_time is excel_export._format_display_time

    assert results_service.ReviewError is review_service.ReviewError
    assert results_service._write_review is review_service._write_review
    assert results_service.apply_review is review_service.apply_review
    assert results_service.review_cluster is review_service.review_cluster

    assert results_service.task_diff is task_diff_service.task_diff
    assert results_service._evidence_identity is task_diff_service._evidence_identity
    assert (
        results_service._evidence_identity_label
        is task_diff_service._evidence_identity_label
    )


def test_split_modules_expose_callable_public_entrypoints():
    for function in (
        excel_export.export_excel,
        review_service.apply_review,
        review_service.review_cluster,
        task_diff_service.task_diff,
    ):
        assert callable(function)

    # 共享文案仍由统一外观层提供
    assert results_service.RISK_LABELS["high"] == "高"
    assert results_service.REVIEW_LABELS["confirmed"] == "确认异常线索"
    assert results_service._format_display_time(None) == ""
