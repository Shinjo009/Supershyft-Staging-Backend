"""Schema tests for privacypolicy_termsandconditions_consent (True or Null only)."""

import pytest
from pydantic import ValidationError

from modules.users.schemas import EmployeeCreateUserRequest, SubProfileCreate


def test_employee_create_rejects_consent_false():
    with pytest.raises(ValidationError):
        EmployeeCreateUserRequest.model_validate(
            {
                "phone": "9000000001",
                "age": 30,
                "privacypolicy_termsandconditions_consent": False,
            }
        )


def test_employee_create_accepts_consent_true_and_null():
    true_model = EmployeeCreateUserRequest.model_validate(
        {
            "phone": "9000000001",
            "age": 30,
            "privacypolicy_termsandconditions_consent": True,
        }
    )
    assert true_model.privacypolicy_termsandconditions_consent is True

    null_model = EmployeeCreateUserRequest.model_validate(
        {
            "phone": "9000000002",
            "age": 30,
            "privacypolicy_termsandconditions_consent": None,
        }
    )
    assert null_model.privacypolicy_termsandconditions_consent is None

    omitted = EmployeeCreateUserRequest.model_validate(
        {"phone": "9000000003", "age": 30}
    )
    assert omitted.privacypolicy_termsandconditions_consent is None


def test_sub_profile_create_rejects_consent_false():
    with pytest.raises(ValidationError):
        SubProfileCreate.model_validate(
            {
                "age": 28,
                "first_name": "Sam",
                "last_name": "Lee",
                "gender": "male",
                "relationship": "spouse",
                "privacypolicy_termsandconditions_consent": False,
            }
        )
