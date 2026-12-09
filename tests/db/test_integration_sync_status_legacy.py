from db.column_types import (
    IntegrationSyncStatusColumn,
    STATUS_INTEGRATION_SYNC,
)


def test_reconciled_status_code_is_backward_compatible():
    status_type = IntegrationSyncStatusColumn

    assert STATUS_INTEGRATION_SYNC["reconciled"] == 5
    assert status_type.process_bind_param("reconciled", None) == 5
    assert status_type.process_result_value(5, None) == "reconciled"
