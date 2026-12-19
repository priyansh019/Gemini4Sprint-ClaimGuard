"""Pydantic v2 domain models, LLM structured output schemas, and API contracts."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


ConfidenceLevel = Literal["high", "medium", "low", "unreadable"]
ClaimStatus = Literal[
    "Draft",
    "Auditing",
    "Action Needed (Query Risk)",
    "Addendum Signed",
    "Clean Claim Ready",
    "Exported (Sandbox)",
]
ClaimUseEnum = Literal["preauthorization", "claim", "predetermination"]
AdmissionType = Literal["emergency", "planned"]
RuleVerdictEnum = Literal["PASS", "WARN", "FAIL"]
RuleSeverityEnum = Literal["BLOCKING_QUERY", "DEDUCTION_RISK", "ADVISORY"]

DocumentSlot = Literal[
    "admission_note",
    "vitals_chart",
    "lab_report",
    "discharge_summary",
    "itemized_bill",
    "policy_card",
    "doctor_addendum",
]


class EvidenceField(BaseModel):
    """Single extracted clinical/billing datum grounded to source document & quote."""

    value: str = Field(
        description="Extracted value or 'unreadable' if illegible, or 'missing' if absent."
    )
    source_doc_id: str = Field(default="", description="Document ID where datum appears.")
    source_page: int = Field(default=1, ge=1)
    exact_quote: str = Field(default="", description="Verbatim snippet from the document.")
    confidence: ConfidenceLevel = Field(default="medium")


class DiagnosisItem(BaseModel):
    text: str
    is_primary: bool = True
    source_doc_id: str = ""
    source_page: int = 1
    exact_quote: str = ""
    confidence: ConfidenceLevel = "high"


class VitalsRecord(BaseModel):
    bp_systolic: Optional[EvidenceField] = None
    bp_diastolic: Optional[EvidenceField] = None
    heart_rate_bpm: Optional[EvidenceField] = None
    spo2_percent: Optional[EvidenceField] = None
    temperature_f: Optional[EvidenceField] = None
    respiratory_rate: Optional[EvidenceField] = None
    gcs_score: Optional[EvidenceField] = None
    sofa_score: Optional[EvidenceField] = None
    oxygen_or_organ_support: Optional[EvidenceField] = None


class MedicationItem(BaseModel):
    name: str
    dose_route: str = ""
    duration_days: int = 1
    is_high_cost_or_restricted: bool = False
    justification_present: bool = False
    source_doc_id: str = ""
    source_page: int = 1
    exact_quote: str = ""
    confidence: ConfidenceLevel = "high"


class LabResultItem(BaseModel):
    test_name: str
    result_value: str
    reported_at_iso: str = ""
    is_attached_report: bool = False
    source_doc_id: str = ""
    source_page: int = 1
    exact_quote: str = ""
    confidence: ConfidenceLevel = "high"


class BillLineItem(BaseModel):
    line_no: int = 1
    description: str
    category: Literal[
        "room_icu",
        "room_ward",
        "pharmacy",
        "diagnostics",
        "procedure_ot",
        "consultation",
        "consumable",
        "other",
    ] = "other"
    quantity: str = "1"
    unit_price_inr: str = "0.00"
    line_total_inr: str = "0.00"
    is_non_payable_suspected: bool = False
    source_doc_id: str = ""
    source_page: int = 1
    exact_quote: str = ""
    confidence: ConfidenceLevel = "high"


class ExtractedClaimData(BaseModel):
    """Strict Pydantic v2 schema returned by Agent 1 (zero dict[str, Any] or Decimal)."""

    patient_synthetic_name: EvidenceField
    patient_synthetic_id: EvidenceField
    patient_age_years: EvidenceField
    patient_gender: EvidenceField
    policy_number: EvidenceField
    practitioner_name: EvidenceField
    practitioner_reg_id: EvidenceField
    admission_timestamp_raw: EvidenceField
    discharge_timestamp_raw: EvidenceField
    preauth_filed_timestamp_raw: EvidenceField
    invoice_timestamp_raw: EvidenceField
    diagnoses: list[DiagnosisItem] = Field(default_factory=list)
    vitals: VitalsRecord = Field(default_factory=VitalsRecord)
    room_type: EvidenceField
    icu_days: int = 0
    ward_days: int = 0
    medications: list[MedicationItem] = Field(default_factory=list)
    lab_results: list[LabResultItem] = Field(default_factory=list)
    referenced_missing_reports: list[str] = Field(default_factory=list)
    bill_lines: list[BillLineItem] = Field(default_factory=list)
    stated_bill_grand_total_inr: EvidenceField
    clinical_summary_factual: str = ""
    unreadable_fields: list[str] = Field(default_factory=list)
    detected_suspicious_override_text: list[str] = Field(default_factory=list)


class MappedDiagnosisCode(BaseModel):
    raw_diagnosis: str
    icd10_code: str
    icd10_display: str
    match_method: Literal["exact_alias", "token_overlap", "llm_disambiguated", "unmapped"]


class MappedProcedureCode(BaseModel):
    line_no: int
    raw_description: str
    package_code: str
    package_display: str
    match_method: Literal["exact_alias", "token_overlap", "llm_disambiguated", "unmapped"]


class SupportingInfoMapping(BaseModel):
    sequence: int
    doc_id: str
    slot: str
    structured_code: str
    attachment_code: str
    display: str


class CodeMappingResult(BaseModel):
    claim_use: ClaimUseEnum
    claim_use_normalized_from: str = ""
    diagnoses: list[MappedDiagnosisCode] = Field(default_factory=list)
    procedures: list[MappedProcedureCode] = Field(default_factory=list)
    supporting_info: list[SupportingInfoMapping] = Field(default_factory=list)
    unmapped_warnings: list[str] = Field(default_factory=list)


class Agent2DisambiguationItem(BaseModel):
    raw_term: str
    chosen_code: str


class Agent2DisambiguationResponse(BaseModel):
    diagnosis_choices: list[Agent2DisambiguationItem] = Field(default_factory=list)
    procedure_choices: list[Agent2DisambiguationItem] = Field(default_factory=list)


class ArithmeticLineIssue(BaseModel):
    line_no: int
    description: str
    issue: str


class ArithmeticSummary(BaseModel):
    computed_itemized_sum_inr: str
    stated_bill_grand_total_inr: str
    bill_discrepancy_inr: str
    has_arithmetic_mismatch: bool
    duplicate_lines: list[str] = Field(default_factory=list)
    non_payable_items: list[str] = Field(default_factory=list)
    non_payable_total_inr: str = "0.00"
    room_rent_per_day_inr: str = "0.00"
    room_rent_cap_inr: str = "0.00"
    room_rent_excess_ratio: str = "0.00"
    estimated_deduction_risk_inr: str = "0.00"
    line_issues: list[ArithmeticLineIssue] = Field(default_factory=list)


class ValidatorCheckItem(BaseModel):
    check_id: str
    name: str
    passed: bool
    details: str


class ValidatorReport(BaseModel):
    layer1_passed: bool
    layer2_enabled: bool = False
    layer2_status: str = "DISABLED (Layer-1 Pure Python Active, $0)"
    error_count: int
    warning_count: int
    checks: list[ValidatorCheckItem] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    arithmetic: ArithmeticSummary


class RuleVerdict(BaseModel):
    rule_id: str
    title: str
    clause_citation: str
    verdict: RuleVerdictEnum
    severity: RuleSeverityEnum
    estimated_deduction_inr: str = "0.00"
    finding: str
    missing_proof: str = ""
    remediation_prompt: str = ""
    clinician_checklist_field: str = ""


class Agent3RuleComment(BaseModel):
    rule_id: str
    adjudicator_assessment: str
    policy_risk_rationale: str
    recommended_doctor_prompt: str


class Agent3AdjudicationNotes(BaseModel):
    overall_tpa_stance: str
    rule_comments: list[Agent3RuleComment] = Field(default_factory=list)
    detected_manipulation_attempt: bool = False
    manipulation_notes: str = ""


class TPAAuditResult(BaseModel):
    readiness_score: int = Field(ge=0, le=100)
    blocking_query_count: int = Field(ge=0)
    deduction_risk_count: int = Field(ge=0)
    advisory_count: int = Field(ge=0)
    total_deduction_risk_inr: str = "0.00"
    verdicts: list[RuleVerdict] = Field(default_factory=list)
    overall_tpa_stance: str = ""


class SecurityAlert(BaseModel):
    alert_id: str
    doc_id: str
    pattern_matched: str
    excerpt_redacted: str
    action_taken: str = "BLOCKED_UNTRUSTED_OVERRIDE"
    timestamp_ist: str


class StageTrace(BaseModel):
    stage_name: str
    status: Literal["PASS", "WARN", "FAIL"]
    latency_ms: int
    inputs_summary: str
    outputs_summary: str
    tool_calls: list[str] = Field(default_factory=list)
    thought_summary: str = ""
    security_alerts: list[SecurityAlert] = Field(default_factory=list)


class RunTelemetry(BaseModel):
    model_primary: str
    model_fast: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    total_latency_ms: int = 0
    estimated_usd: str = "0.000000"
    cached_replay: bool = False


class RunDiffSummary(BaseModel):
    before_run_id: str
    after_run_id: str
    before_score: int
    after_score: int
    before_blocking_queries: int
    after_blocking_queries: int
    before_deduction_risk_inr: str
    after_deduction_risk_inr: str
    resolved_rules: list[str] = Field(default_factory=list)
    summary_text: str


class PreCheckFileResult(BaseModel):
    passed: bool
    filename: str
    mime_type: str
    detected_type: str
    size_bytes: int
    sha256: str
    single_base64_verified: bool
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class DocumentRecord(BaseModel):
    doc_id: str
    claim_id: str
    slot: DocumentSlot
    filename: str
    mime_type: str
    size_bytes: int
    sha256: str
    gcs_uri: str
    precheck_passed: bool
    single_base64_verified: bool
    uploaded_by_role: str
    uploaded_at: str


class AddendumItemInput(BaseModel):
    rule_id: str
    decision: Literal["confirm", "reject"] = "confirm"
    clinician_note: str = ""
    spo2_value: str = ""
    sofa_or_gcs_value: str = ""
    culture_or_empiric_rationale: str = ""
    timing_justification: str = ""


class AddendumSubmission(BaseModel):
    practitioner_name: str = "Dr. Kavita Deshmukh (Synthetic Duty Doctor)"
    practitioner_id: str = "NMC-SYN-88412"
    items: list[AddendumItemInput] = Field(default_factory=list)


class ClaimCreateRequest(BaseModel):
    patient_alias: str = "Synthetic Patient"
    payer_id: str = "SYN-PAYER-STAR-01"
    claim_use: str = "preauthorization"
    admission_type: AdmissionType = "emergency"
    sla_window_minutes: int = 60
    insurer_received_at: str = ""


class ExportConfirmRequest(BaseModel):
    confirmed_by_name: str = "Rohan Kulkarni (Billing Desk)"
    acknowledgement: bool = True
    notes: str = ""
