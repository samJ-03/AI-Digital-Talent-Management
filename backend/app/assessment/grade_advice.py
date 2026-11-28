"""Obtain optional, grounded scoring advice from the existing grade workflow."""
import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.ai_runtime.generation_types import AiConfigSnapshot, Evidence, GenerationRequest
from app.ai_runtime.models import AiRun, ModelConfig, PromptVersion, WorkflowConfig


class GradeSuggestion(BaseModel):
    """A proposed score for one answer, never a formal score."""

    model_config = ConfigDict(extra='forbid', strict=True)
    answer_id: str = Field(pattern=r'^[1-9][0-9]{0,19}$')
    score: str = Field(pattern=r'^[0-9]{1,4}(\.[0-9]{1,2})?$')
    reason: str = Field(min_length=1, max_length=500)


class GradeDraft(BaseModel):
    """Allow only per-answer proposals and citations to the supplied evidence."""

    model_config = ConfigDict(extra='forbid', strict=True)
    items: list[GradeSuggestion] = Field(min_length=1, max_length=50)
    citations: list[Evidence] = Field(min_length=1, max_length=100)


def _snapshot(session, *, lock=False):
    stmt = select(WorkflowConfig).where(WorkflowConfig.task_type == 'grade')
    flow = session.scalar(stmt.with_for_update() if lock else stmt)
    if flow is None or not flow.enabled or not flow.model_config_id or not flow.prompt_version_id:
        return None
    model = session.get(ModelConfig, flow.model_config_id, with_for_update=lock, populate_existing=lock)
    if model is None or not model.enabled or not all(
        model.capabilities.get(key) is True for key in ('verified', 'text', 'json')
    ):
        return None
    return (AiConfigSnapshot(flow.model_config_id, flow.prompt_version_id, flow.timeout_seconds,
                             flow.max_retries, flow.config_revision), model.row_version)


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


@dataclass(frozen=True)
class PreparedAdvice:
    """Recheck the model run, workflow and frozen inputs inside the grading transaction."""

    config: AiConfigSnapshot
    model_version: int
    run_id: int
    refs: list[dict[str, str]]
    sources: dict[int, str]
    output: dict
    scores: dict[int, tuple]

    def current(self, uow, items):
        """Ignore optional advice when its authorizing config or source no longer matches."""
        session = uow.session
        if _snapshot(session, lock=True) != (self.config, self.model_version):
            return {}
        run = session.get(AiRun, self.run_id, with_for_update=True, populate_existing=True)
        if (run is None or run.state != 'succeeded' or run.task_type != 'grade'
                or run.source_refs != self.refs or run.validated_output != self.output
                or run.model_config_id != self.config.model_config_id
                or run.prompt_version_id != self.config.prompt_version_id):
            return {}
        return {
            a.id: (*self.scores[a.id], run.id) for a, i in items
            if a.id in self.scores and self.sources[a.id] == _fingerprint(
                (a.answer_revision, (a.answer or {}).get('text'), i.stem, i.rubric, i.max_score))
        }


class GradeAdviser:
    """Use one bounded model request per attempt; an unavailable model leaves manual review."""

    def __init__(self, uow_factory, gateway):
        self.uow_factory = uow_factory
        self.gateway = gateway

    def __call__(self, inputs):
        """Send only frozen short-answer text and its question/rubric without applicant metadata."""
        if not 1 <= len(inputs) <= 50:
            return None
        with self.uow_factory() as uow:
            snapshot = _snapshot(uow.session)
            if snapshot is None:
                return None
            config, model_version = snapshot
            prompt = uow.session.get(PromptVersion, config.prompt_version_id)
            if prompt is None:
                return None
            schema = prompt.output_schema
        refs, evidence, sources, values = [], [], {}, {}
        for answer_id, revision, text, stem, rubric, maximum in inputs:
            source = {'source_type': 'exam_answer', 'source_id': str(answer_id)}
            context = json.dumps({'stem': stem, 'rubric': rubric, 'max_score': str(maximum)}, ensure_ascii=False)
            if len(context) > 20000:
                return None
            refs.append(source)
            evidence.extend((Evidence(**source, locator='answer', quote=text),
                             Evidence(**source, locator='frozen_item', quote=context)))
            sources[answer_id] = _fingerprint((revision, text, stem, rubric, maximum))
            values[answer_id] = maximum
        result = self.gateway.generate(GenerationRequest(
            task_type='grade', model_config_id=config.model_config_id, prompt_version_id=config.prompt_version_id,
            input_refs=refs, evidence=evidence, output_schema=schema), GradeDraft, snapshot=config)
        scores = {}
        for suggestion in result.value.items:
            key = int(suggestion.answer_id)
            score = Decimal(suggestion.score)
            citations = [e for e in result.value.citations if e.source_id == suggestion.answer_id]
            if (key in scores or key not in values or score > values[key] or not suggestion.reason.strip()
                    or not any(e.locator == 'answer' for e in citations)):
                return None
            scores[key] = (score, {'reason': suggestion.reason, 'citations': [e.model_dump() for e in citations]})
        return PreparedAdvice(config, model_version, result.ai_run_id, refs, sources,
                              result.value.model_dump(mode='json'), scores)
