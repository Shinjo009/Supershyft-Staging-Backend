"""Pydantic schemas for users APIs."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, EmailStr, Field, model_validator, validator

from common.masking import looks_masked
from common.validation import (
    AddressText,
    CityStateCountry,
    EngagementCode,
    OptionalAddressText,
    OptionalCityStateCountry,
    OptionalEngagementCode,
    OptionalLandmarkText,
    OptionalPersonName,
    OptionalPhoneStr,
    OptionalPinCode,
    OptionalSafeDisplayName,
    OptionalShortSafeText,
    OptionalSlugKey,
    PersonName,
    PhoneStr,
    PinCode,
    PositiveIntId,
    SafeDisplayName,
    ShortSafeText,
    StatusStr,
    SlugKey,
    ValidationError,
    _validate_phone,
    validate_nested_strings,
)
from modules.questionnaire.schemas import ResponseItem
from modules.users.age_policy import MAXIMUM_ACCOUNT_AGE, MINIMUM_ACCOUNT_AGE, MINIMUM_AGE_MESSAGE

_ALLOWED_DIET_PREFERENCES = {"veg", "non_veg", "vegan", "jain", "eggetarian", "keto"}

# Consent may be True or omitted/null; False is rejected at the schema layer.
ConsentTrueOrNull = Literal[True] | None


def _validate_new_user_age(v: int) -> int:
    if v < MINIMUM_ACCOUNT_AGE or v > MAXIMUM_ACCOUNT_AGE:
        if v < MINIMUM_ACCOUNT_AGE:
            raise ValueError(MINIMUM_AGE_MESSAGE)
        raise ValueError(f"Age must be between {MINIMUM_ACCOUNT_AGE} and {MAXIMUM_ACCOUNT_AGE}")
    return v
_ALLOWED_ALLERGIES = {"peanuts", "dairy", "eggs", "fish", "soy", "wheat", "sesame", "mustard", "corn", "other"}


class OnboardCategoryQuestionnaire(BaseModel):
    """Per-category answers embedded in public onboard (same shape as PUT responses)."""

    responses: list[ResponseItem] = Field(default_factory=list, max_length=500)


class UserProfileResponse(BaseModel):
    user_id: int
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    age: Optional[int] = None
    phone: str
    email: Optional[EmailStr] = None
    profile_photo: Optional[str] = None
    date_of_birth: Optional[date] = None
    dob_provenance: Optional[str] = None
    gender: Optional[str] = None
    address: Optional[str] = None
    pin_code: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    country: Optional[str] = None
    referred_by: Optional[str] = None
    is_participant: Optional[bool] = None
    status: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class UpdateMyProfileRequest(BaseModel):
    age: int
    first_name: OptionalPersonName = None
    last_name: OptionalPersonName = None
    phone: OptionalPhoneStr = None
    email: Optional[EmailStr] = None
    profile_photo: Optional[str] = Field(default=None, max_length=500)
    date_of_birth: Optional[date] = None
    gender: OptionalSafeDisplayName = None
    address: OptionalAddressText = None
    pin_code: OptionalPinCode = None
    city: OptionalCityStateCountry = None
    state: OptionalCityStateCountry = None
    country: OptionalCityStateCountry = None

    @validator("age")
    def age_must_be_valid(cls, v):
        if v < 1 or v > 120:
            raise ValueError("Age must be between 1 and 120")
        return v


class UserAddressCreate(BaseModel):
    address_line1: AddressText
    address_line2: OptionalAddressText = None
    landmark: OptionalLandmarkText = None
    city: CityStateCountry
    state: OptionalCityStateCountry = None
    pincode: PinCode
    is_default: Optional[bool] = None


class UserAddressUpdate(BaseModel):
    address_line1: OptionalAddressText = None
    address_line2: OptionalAddressText = None
    landmark: OptionalLandmarkText = None
    city: OptionalCityStateCountry = None
    state: OptionalCityStateCountry = None
    pincode: OptionalPinCode = None
    is_default: Optional[bool] = None


class UserAddressResponse(BaseModel):
    user_address_id: int
    user_id: int
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    landmark: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    pincode: Optional[str] = None
    address: Optional[str] = None
    is_default: bool
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class SportsPlaylistPayload(BaseModel):
    sportIds: list[str] = Field(default_factory=list)
    otherSelected: bool = False
    otherNote: str = ""


class UserPreferencesResponse(BaseModel):
    preference_id: int
    user_id: int
    push_enabled: bool
    email_enabled: bool
    sms_enabled: bool
    access_to_files: bool
    store_downloaded_files: bool
    diet_preference: str | None
    allergies: list[str]
    sports_playlists: SportsPlaylistPayload | None = None
    updated_at: datetime


class UserPreferencesUpdate(BaseModel):
    push_enabled: Optional[bool] = None
    email_enabled: Optional[bool] = None
    sms_enabled: Optional[bool] = None
    access_to_files: Optional[bool] = None
    store_downloaded_files: Optional[bool] = None
    diet_preference: str | None = None
    allergies: list[str] | None = None
    sports_playlists: SportsPlaylistPayload | None = None

    @validator("diet_preference")
    def validate_diet_preference(cls, value):
        if value is not None and value not in _ALLOWED_DIET_PREFERENCES:
            raise ValueError("Invalid diet preference. Allowed: veg, non_veg, vegan, jain, eggetarian, keto")
        return value

    @validator("allergies")
    def validate_allergies(cls, value):
        if value is None:
            return value
        for item in value:
            if item not in _ALLOWED_ALLERGIES:
                raise ValueError(f"Invalid allergy value: {item}")
        return value


class UpcomingSlotEngagement(BaseModel):
    engagement_type: Literal["b2b", "b2c"]
    engagement_code: str
    organization_name: str | None = None


class UpcomingSlotTiming(BaseModel):
    slot_start_time: str
    slot_end_time: str
    engagement_date: date
    is_sample_collected: bool
    cabin: str | None = None


class UpcomingSlotLocation(BaseModel):
    type: Literal["venue", "home_collection"]
    display: str


class UpcomingSlotItem(BaseModel):
    engagement: UpcomingSlotEngagement
    slot: UpcomingSlotTiming
    location: UpcomingSlotLocation


class UpcomingSlotResponse(BaseModel):
    has_scheduled_slot: bool
    slots: list[UpcomingSlotItem]


class SubProfileCreate(BaseModel):
    age: int
    first_name: PersonName
    last_name: PersonName
    date_of_birth: Optional[date] = None
    gender: SafeDisplayName
    relationship: Literal["spouse", "child", "sibling", "parent", "grandparent", "other"]
    phone: OptionalPhoneStr = None
    email: Optional[EmailStr] = None
    city: OptionalCityStateCountry = None
    privacypolicy_termsandconditions_consent: ConsentTrueOrNull = None

    @validator("age")
    def age_must_be_valid(cls, v):
        return _validate_new_user_age(v)


class SubProfileUpdate(BaseModel):
    age: int
    first_name: OptionalPersonName = None
    last_name: OptionalPersonName = None
    date_of_birth: Optional[date] = None
    gender: OptionalSafeDisplayName = None
    relationship: Optional[Literal["spouse", "child", "sibling", "parent", "grandparent", "other"]] = None
    phone: OptionalPhoneStr = None
    email: Optional[EmailStr] = None
    city: OptionalCityStateCountry = None
    address: OptionalAddressText = None

    @validator("age")
    def age_must_be_valid(cls, v):
        if v < 1 or v > 120:
            raise ValueError("Age must be between 1 and 120")
        return v


class SubProfileResponse(BaseModel):
    user_id: int
    first_name: str
    last_name: str
    age: int
    date_of_birth: date | None
    gender: str
    relationship: str
    phone: str
    email: str
    parent_id: int | None
    status: str


class UnlinkRequest(BaseModel):
    """Unlink a sub-profile from its parent. Sub-profile phone must differ from the parent's."""

    child_user_id: PositiveIntId | None = None


class BookBioAiRequest(BaseModel):
    """Authenticated B2C booking: new engagement, slot, assessment instance, Metsights record (when configured)."""

    blood_collection_date: date
    blood_collection_time_slot: ShortSafeText
    diagnostic_package_id: PositiveIntId | None = None
    address: OptionalAddressText = None
    pincode: OptionalPinCode = None
    city: OptionalCityStateCountry = None


class BookBioAiMemberPayload(BaseModel):
    """One member in a batch Bio AI or blood-test booking."""

    user_id: PositiveIntId
    address: AddressText
    pincode: PinCode
    city: CityStateCountry
    blood_collection_date: date
    blood_collection_time_slot: ShortSafeText
    diagnostic_package_id: PositiveIntId


class BookBioAiBatchRequest(BaseModel):
    members: list[BookBioAiMemberPayload] = Field(..., min_length=1, max_length=10)

    @model_validator(mode="after")
    def unique_member_user_ids(self) -> "BookBioAiBatchRequest":
        ids = [m.user_id for m in self.members]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate user_id in members")
        return self


class BookBloodTestBatchRequest(BaseModel):
    members: list[BookBioAiMemberPayload] = Field(..., min_length=1, max_length=10)

    @model_validator(mode="after")
    def unique_member_user_ids(self) -> "BookBloodTestBatchRequest":
        ids = [m.user_id for m in self.members]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate user_id in members")
        return self


class PublicUserOnboardRequest(BaseModel):
    """Payload for B2C onboarding.

    When ``user_id`` is provided, the existing user is loaded and any non-null personal
    fields in the payload overwrite stored values. Without ``user_id``, ``age`` and
    ``phone`` remain required (create / get-or-create by phone only).
    """

    user_id: PositiveIntId | None = None

    age: Optional[int] = None
    first_name: OptionalPersonName = None
    last_name: OptionalPersonName = None
    email: Optional[EmailStr] = None
    phone: OptionalPhoneStr = None
    gender: OptionalSafeDisplayName = None
    dob: Optional[date] = None
    address: OptionalAddressText = None
    pincode: OptionalPinCode = None
    city: OptionalCityStateCountry = None
    state: OptionalCityStateCountry = None
    country: OptionalCityStateCountry = None

    # Must match an active row in engagement_types.code (validated in service).
    # When omitted, platform_settings.b2c_default_engagement_type is used.
    engagement_type: SlugKey | None = None

    # Optional override of platform B2C onboarding defaults for this engagement type.
    diagnostic_package_id: PositiveIntId | None = None

    # Optional only when engagement_type is "vifc"; required for all other types.
    blood_collection_date: Optional[date] = None
    blood_collection_time_slot: OptionalShortSafeText = None

    participants_employee_id: OptionalSafeDisplayName = None
    participant_department: OptionalSafeDisplayName = None
    participant_blood_group: OptionalSafeDisplayName = None
    # Legacy fields (deprecated, kept for backward compat)
    want_doctor_consultation: Optional[bool] = None
    want_nutritionist_consultation: Optional[bool] = None
    want_doctor_and_nutritionist_consultation: Optional[bool] = None
    # New field: { expert_type: { want, date, cabin, slot, expert_id } }
    consultations: Optional[dict[str, Any]] = None

    # Optional: category_key -> { responses: [{ question_id, answer }, ...] }
    questionnaire: Optional[dict[str, OnboardCategoryQuestionnaire]] = None
    privacypolicy_termsandconditions_consent: ConsentTrueOrNull = None

    @model_validator(mode="after")
    def require_personal_fields_without_user_id(self):
        if self.user_id is not None:
            return self
        if self.phone is None or not str(self.phone).strip():
            raise ValueError("phone is required when user_id is not provided")
        if self.age is None:
            raise ValueError("age is required when user_id is not provided")
        _validate_new_user_age(int(self.age))
        return self

    @model_validator(mode="after")
    def require_blood_fields_unless_vifc(self):
        code = (self.engagement_type or "").strip().lower()
        if not code:
            return self
        if code == "vifc":
            return self
        if self.blood_collection_date is None:
            raise ValueError("blood_collection_date is required")
        slot = (self.blood_collection_time_slot or "").strip()
        if not slot:
            raise ValueError("blood_collection_time_slot is required")
        self.blood_collection_time_slot = slot
        return self

    @model_validator(mode="after")
    def sanitize_nested_inputs(self):
        if self.questionnaire is not None:
            validate_nested_strings(self.questionnaire)
        if self.consultations is not None:
            validate_nested_strings(self.consultations)
        return self

    @model_validator(mode="after")
    def normalize_consultations(self):
        from modules.experts.consultations import empty_preference, normalize_consultations_map

        if self.consultations is None:
            doctor = bool(self.want_doctor_consultation or self.want_doctor_and_nutritionist_consultation)
            nutritionist = bool(self.want_nutritionist_consultation or self.want_doctor_and_nutritionist_consultation)
            built: dict[str, Any] = {}
            if doctor:
                built["doctor"] = empty_preference(want=True)
            if nutritionist:
                built["nutritionist"] = empty_preference(want=True)
            self.consultations = built
        else:
            self.consultations = normalize_consultations_map(self.consultations)
        return self


class EngagementUserOnboardRequest(BaseModel):
    """Payload for B2B onboarding into an existing engagement.

    The canonical B2B flow uses `referred_by` to carry the engagement_code.
    The path param is supported for backward compatibility.
    """

    age: int
    first_name: OptionalPersonName = None
    last_name: OptionalPersonName = None
    email: Optional[EmailStr] = None
    phone: PhoneStr
    gender: OptionalSafeDisplayName = None
    dob: Optional[date] = None
    address: OptionalAddressText = None
    pincode: OptionalPinCode = None
    city: OptionalCityStateCountry = None
    state: OptionalCityStateCountry = None
    country: OptionalCityStateCountry = None
    privacypolicy_termsandconditions_consent: ConsentTrueOrNull = None

    referred_by: OptionalEngagementCode = None

    blood_collection_date: date
    blood_collection_time_slot: ShortSafeText
    blood_collection_cabin: OptionalSlugKey = None

    participants_employee_id: OptionalSafeDisplayName = None
    participant_department: OptionalSafeDisplayName = None
    participant_blood_group: OptionalSafeDisplayName = None
    # Legacy fields (deprecated, kept for backward compat)
    want_doctor_consultation: Optional[bool] = None
    want_nutritionist_consultation: Optional[bool] = None
    want_doctor_and_nutritionist_consultation: Optional[bool] = None
    # New field: { expert_type: { want, date, cabin, slot, expert_id } }
    consultations: Optional[dict[str, Any]] = None
    booker_message: str | None = Field(default=None, max_length=1000)
    blood_collection_time_slot_id: str | None = Field(default=None, max_length=50)

    @model_validator(mode="after")
    def sanitize_consultations(self):
        if self.consultations is not None:
            validate_nested_strings(self.consultations)
        return self

    @model_validator(mode="after")
    def normalize_consultations(self):
        from modules.experts.consultations import empty_preference, normalize_consultations_map

        if self.consultations is None:
            doctor = bool(self.want_doctor_consultation or self.want_doctor_and_nutritionist_consultation)
            nutritionist = bool(self.want_nutritionist_consultation or self.want_doctor_and_nutritionist_consultation)
            built: dict[str, Any] = {}
            if doctor:
                built["doctor"] = empty_preference(want=True)
            if nutritionist:
                built["nutritionist"] = empty_preference(want=True)
            self.consultations = built
        else:
            self.consultations = normalize_consultations_map(self.consultations)
        return self

    @validator("age")
    def age_must_be_valid(cls, v):
        return _validate_new_user_age(v)


class UserOnboardResponse(BaseModel):
    user_id: int
    created: bool
    is_participant: bool
    engagement_id: Optional[int] = None
    engagement_code: Optional[str] = None
    engagement_participant_id: Optional[int] = None
    assessment_instance_id: Optional[int] = None
    metsights_record_id: Optional[str] = None
    preview_available: bool = False
    payment_required: bool = False
    otp_session_id: Optional[int] = None


class EngagementOnboardVerifyPayRequest(BaseModel):
    phone: PhoneStr
    otp: str = Field(min_length=4, max_length=10)
    discount_code: str | None = None


class EngagementOnboardConfirmPaymentRequest(BaseModel):
    razorpay_payment_id: str = Field(min_length=1)
    razorpay_order_id: str = Field(min_length=1)
    razorpay_signature: str = Field(min_length=1)


class FamilyOnboardBookerPayload(BaseModel):
    name: ShortSafeText
    phone: PhoneStr
    email: EmailStr
    age: int

    @validator("age")
    def age_must_be_valid(cls, v):
        return _validate_new_user_age(v)


class FamilyOnboardMemberPayload(BaseModel):
    name: ShortSafeText
    phone: PhoneStr
    email: Optional[EmailStr] = None
    relation: Literal["spouse", "child", "sibling", "parent", "grandparent", "other"]
    age: int
    gender: OptionalSafeDisplayName = None
    dob: Optional[date] = None
    engagement_type: SlugKey | None = None
    diagnostic_package_id: PositiveIntId | None = None
    blood_collection_date: Optional[date] = None
    blood_collection_time_slot: OptionalShortSafeText = None
    blood_collection_time_slot_id: str | None = Field(default=None, max_length=50)
    address: OptionalAddressText = None
    pincode: OptionalPinCode = None
    city: OptionalCityStateCountry = None
    state: OptionalCityStateCountry = None
    country: OptionalCityStateCountry = None
    booker_message: str | None = Field(default=None, max_length=1000)

    @validator("age")
    def age_must_be_valid(cls, v):
        return _validate_new_user_age(v)

    @model_validator(mode="after")
    def require_blood_fields_unless_vifc(self):
        code = (self.engagement_type or "").strip().lower()
        if not code:
            return self
        if code == "vifc":
            return self
        if self.blood_collection_date is None:
            raise ValueError("blood_collection_date is required")
        slot = (self.blood_collection_time_slot or "").strip()
        if not slot:
            raise ValueError("blood_collection_time_slot is required")
        self.blood_collection_time_slot = slot
        return self


class FamilyOnboardStartRequest(BaseModel):
    booker: FamilyOnboardBookerPayload
    members: list[FamilyOnboardMemberPayload] = Field(..., min_length=1, max_length=10)
    discount_code: str | None = Field(default=None, max_length=64)
    privacypolicy_termsandconditions_consent: ConsentTrueOrNull = None

    @model_validator(mode="after")
    def unique_member_phones(self):
        phones = [str(m.phone).strip() for m in self.members]
        if len(phones) != len(set(phones)):
            raise ValueError("Duplicate phone in members")
        return self


class FamilyOnboardMemberResponse(BaseModel):
    user_id: int
    engagement_id: int
    engagement_code: str
    engagement_participant_id: int
    sub_profile_created: bool


class FamilyOnboardStartResponse(BaseModel):
    booker_user_id: int
    otp_session_id: int
    payment_required: bool = True
    members: list[FamilyOnboardMemberResponse]


class FamilyOnboardVerifyPayRequest(BaseModel):
    phone: PhoneStr
    otp: str = Field(min_length=4, max_length=10)
    engagement_ids: list[PositiveIntId] = Field(..., min_length=1, max_length=10)
    discount_code: str | None = None

    @model_validator(mode="after")
    def unique_engagement_ids(self):
        ids = [int(eid) for eid in self.engagement_ids]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate engagement_id in engagement_ids")
        return self


class FamilyOnboardConfirmPaymentRequest(BaseModel):
    razorpay_payment_id: str = Field(min_length=1)
    razorpay_order_id: str = Field(min_length=1)
    razorpay_signature: str = Field(min_length=1)


class VifcQuickStartRequest(BaseModel):
    """Public VIFC quick-start: onboard with engagement_type=vifc then start face scan.

    When ``user_id`` is provided, personal profile fields are optional and ignored.
    Without ``user_id``, ``age`` and ``phone`` remain required.
    """

    user_id: PositiveIntId | None = None

    age: Optional[int] = None
    first_name: OptionalPersonName = None
    last_name: OptionalPersonName = None
    email: Optional[EmailStr] = None
    phone: OptionalPhoneStr = None
    gender: OptionalSafeDisplayName = None
    dob: Optional[date] = None
    address: OptionalAddressText = None
    pincode: OptionalPinCode = None
    city: OptionalCityStateCountry = None
    state: OptionalCityStateCountry = None
    country: OptionalCityStateCountry = None
    privacypolicy_termsandconditions_consent: ConsentTrueOrNull = None

    questionnaire: Optional[dict[str, OnboardCategoryQuestionnaire]] = None

    @model_validator(mode="after")
    def require_personal_fields_without_user_id(self):
        if self.user_id is not None:
            return self
        if self.phone is None or not str(self.phone).strip():
            raise ValueError("phone is required when user_id is not provided")
        if self.age is None:
            raise ValueError("age is required when user_id is not provided")
        _validate_new_user_age(int(self.age))
        return self

    @model_validator(mode="after")
    def sanitize_questionnaire(self):
        if self.questionnaire is not None:
            validate_nested_strings(self.questionnaire)
        return self


class VifcQuickStartResponse(BaseModel):
    user_id: int
    created: bool
    is_participant: bool
    engagement_id: Optional[int] = None
    engagement_code: Optional[str] = None
    engagement_participant_id: Optional[int] = None
    assessment_instance_id: Optional[int] = None
    metsights_record_id: Optional[str] = None
    face_scan_link: str


class BookingPaymentResponse(BaseModel):
    """Returned by POST /book/bio-ai and POST /book/blood-test after creating bookings + Razorpay order."""

    booking_ids: list[int]
    booking_id: int
    razorpay_order_id: str
    amount_paise: int
    amount_rupees: float
    currency: str = "INR"
    key_id: str


class UserStatusResponse(BaseModel):
    user_id: int
    status: str
    is_active: bool


class EmployeeCreateUserRequest(BaseModel):
    age: Optional[int] = None
    first_name: OptionalPersonName = None
    last_name: OptionalPersonName = None
    phone: PhoneStr
    email: Optional[EmailStr] = None
    profile_photo: Optional[str] = Field(default=None, max_length=500)
    date_of_birth: Optional[date] = None
    gender: OptionalSafeDisplayName = None
    address: OptionalAddressText = None
    pin_code: OptionalPinCode = None
    city: OptionalCityStateCountry = None
    state: OptionalCityStateCountry = None
    country: OptionalCityStateCountry = None
    referred_by: OptionalEngagementCode = None
    is_participant: Optional[bool] = None
    status: StatusStr | None = "active"
    privacypolicy_termsandconditions_consent: ConsentTrueOrNull = None

    @validator("age", pre=True)
    def normalize_optional_age(cls, v):
        if v is None or v == "" or v == 0:
            return None
        return v

    @validator("age")
    def age_must_be_valid(cls, v):
        if v is None:
            return v
        return _validate_new_user_age(int(v))

    @model_validator(mode="after")
    def require_age_or_dob_for_create(self):
        if self.age is None and self.date_of_birth is None:
            raise ValueError("age is required when date_of_birth is not provided")
        return self


class UpdateMetsightsProfileIdRequest(BaseModel):
    """Set or clear a user's Metsights profile id (employee admin)."""

    metsights_profile_id: str = ""


class EmployeeUpdateUserRequest(BaseModel):
    age: Optional[int] = None
    first_name: OptionalPersonName = None
    last_name: OptionalPersonName = None
    phone: str
    email: Optional[str] = None
    profile_photo: Optional[str] = Field(default=None, max_length=500)
    date_of_birth: Optional[date] = None
    gender: OptionalSafeDisplayName = None
    address: OptionalAddressText = None
    pin_code: OptionalPinCode = None
    city: OptionalCityStateCountry = None
    state: OptionalCityStateCountry = None
    country: OptionalCityStateCountry = None
    referred_by: OptionalEngagementCode = None
    is_participant: Optional[bool] = None
    status: StatusStr = "active"

    @validator("phone")
    def phone_must_be_valid_or_masked(cls, v):
        if v is None or not str(v).strip():
            raise ValueError("Phone is required")
        cleaned = str(v).strip()
        if looks_masked(cleaned):
            return cleaned
        try:
            return _validate_phone(cleaned)
        except ValidationError as exc:
            raise ValueError(str(exc)) from exc

    @validator("email")
    def email_must_be_valid_or_masked(cls, v):
        if v is None or v == "":
            return None
        cleaned = str(v).strip()
        if looks_masked(cleaned):
            return cleaned
        from pydantic import TypeAdapter

        try:
            return TypeAdapter(EmailStr).validate_python(cleaned)
        except Exception as exc:
            raise ValueError("Invalid email") from exc

    @validator("age", pre=True)
    def normalize_optional_age(cls, v):
        if v is None or v == "" or v == 0:
            return None
        return v

    @validator("age")
    def age_must_be_valid(cls, v):
        if v is None:
            return v
        if v < 1 or v > 120:
            raise ValueError("Age must be between 1 and 120")
        return v


class MetsightsSyncRecordsRequest(BaseModel):
    """Optional B2B engagement to attach synced Metsights records to."""

    engagement_code: OptionalEngagementCode = None


class ImportMetsightsProfilesRequest(BaseModel):
    """Bulk import Metsights profiles into local users + B2C engagements (employee tooling)."""

    metsights_profile_ids: list[str]

    @validator("metsights_profile_ids")
    def validate_profile_ids(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("metsights_profile_ids must not be empty")
        if len(v) > 50:
            raise ValueError("At most 50 metsights_profile_ids per request")
        seen: set[str] = set()
        out: list[str] = []
        for raw in v:
            s = (raw or "").strip()
            if not s:
                raise ValueError("metsights_profile_ids entries cannot be empty")
            if s in seen:
                continue
            seen.add(s)
            out.append(s)
        if not out:
            raise ValueError("metsights_profile_ids must not be empty")
        return out


class ParticipantJourneyCopyQuestionnairesRequest(BaseModel):
    """Copy questionnaire answers from another assessment instance for the same user."""

    source_assessment_instance_id: PositiveIntId
    category_keys: list[str] | None = None


class UserDeleteImpactEngagement(BaseModel):
    engagement_id: int
    engagement_code: str
    engagement_name: Optional[str] = None


class UserDeleteImpactResponse(BaseModel):
    engagements_to_orphan: list[UserDeleteImpactEngagement]


class EmployeeUserListItem(BaseModel):
    user_id: int
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    age: Optional[int] = None
    phone: str
    email: Optional[EmailStr] = None
    profile_photo: Optional[str] = None
    date_of_birth: Optional[date] = None
    city: Optional[str] = None
    status: Optional[str] = None
    is_participant: Optional[bool] = None
    metsights_profile_id: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    parent_id: Optional[int] = None
    relationship: Optional[str] = None
    sub_account_count: int = 0
    sub_accounts: list["EmployeeUserListItem"] = []
    matched_sub_ids: list[int] = []


QuestionnaireStatusLabel = Literal["NOT_STARTED", "IN_PROGRESS", "COMPLETED"]


class OnboardStatusProfileItem(BaseModel):
    user_id: int
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    gender: Optional[str] = None
    age: Optional[int] = None
    employee_id: Optional[str] = None
    department: Optional[str] = None
    blood_group: Optional[str] = None
    address: Optional[str] = None
    pincode: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    country: Optional[str] = None


class OnboardStatusParticipantItem(BaseModel):
    user_id: int
    is_participant: bool
    engagement_date: Optional[str] = None
    blood_collection_cabin: Optional[str] = None
    slot_start_time: Optional[str] = None
    consultations: Optional[dict[str, bool]] = None


class OnboardStatusQuestionnaireItem(BaseModel):
    user_id: int
    status: QuestionnaireStatusLabel | None
    assessment_instance_id: int | None = None


class OnboardStatusResponse(BaseModel):
    profiles: list[OnboardStatusProfileItem]
    onboarding_status: list[OnboardStatusParticipantItem]
    questionnaire_status: list[OnboardStatusQuestionnaireItem]


class OnboardSendOtpRequest(BaseModel):
    phone: PhoneStr
    email: EmailStr | None = Field(default=None, max_length=254)
    camp_code: OptionalSafeDisplayName = None
    engagement_code: OptionalEngagementCode = None

    @model_validator(mode="after")
    def require_camp_or_engagement(self) -> OnboardSendOtpRequest:
        camp = (self.camp_code or "").strip()
        engagement = (self.engagement_code or "").strip()
        if not camp and not engagement:
            raise ValueError("At least one of camp_code or engagement_code is required")
        return self


class OnboardSendOtpResponse(BaseModel):
    session_id: int
    masked_phone: str


class OnboardVerifyOtpRequest(BaseModel):
    session_id: PositiveIntId
    otp: str = Field(min_length=4, max_length=10)
    camp_code: OptionalSafeDisplayName = None
    engagement_code: OptionalEngagementCode = None

    @model_validator(mode="after")
    def require_camp_or_engagement(self) -> OnboardVerifyOtpRequest:
        camp = (self.camp_code or "").strip()
        engagement = (self.engagement_code or "").strip()
        if not camp and not engagement:
            raise ValueError("At least one of camp_code or engagement_code is required")
        return self


class OnboardVerifyOtpVerifyTokens(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class OnboardVerifyOtpResponse(BaseModel):
    user_id: int
    tokens: OnboardVerifyOtpVerifyTokens
