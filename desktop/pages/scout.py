from __future__ import annotations

import time

import streamlit as st

import auth
import ai_service
import cloud_db
import desktop_config
import web_research
from components.branding import mascot_svg
from components.feedback import safe_error
from providers.gemini import ProviderFailure, safe_failure_message
from query_planner import plan_query
from services.request_control import RequestDecision, governor, request_fingerprint


def _deployment_role_research_requested(question: str, *, ai_mode: bool) -> bool:
    """Do not inherit deployment-wide web research in a local workspace.

    A user-configured provider can still generate role criteria, but the local
    mode must never silently fall back to a legacy deployment's web credentials.
    """
    if desktop_config.is_packaged() and st.session_state.get("sme_local_workspace_active", False) is True:
        return False
    return ai_service.should_use_live_role_research(question) if ai_mode else False


def _consume_request_budget(backend: cloud_db.Backend, action: str, request_hash: str) -> RequestDecision:
    consume = getattr(backend, "consume_request_budget", None)
    if not callable(consume):
        return RequestDecision(True, remaining=1)
    return consume(action, request_hash)


def _follow_up_for(updates: dict, answer: str, *, ai_requested: bool = False) -> str:
    intent = str(updates.get("last_intent") or "")
    results = list(updates.get("last_results") or [])
    if intent == "candidate_ambiguity":
        return ""
    if intent == "empty_workspace":
        return "" if "import candidates" in answer.lower() else "Import candidates to start searching."
    if intent in {"exact_candidate_lookup", "candidate_location", "candidate_skills", "candidate_education"}:
        return "Want their skills, experience, or role fit?"
    if results and intent in {"skill_search", "skill_or_domain_search", "structured_keyword_search"}:
        return (
            "You can also ask me to compare this candidate with another candidate."
            if len(results) == 1
            else "I can compare the top two matches against the role requirements."
        )
    if intent == "role_fit_search" and results:
        return "Want me to compare the top two?" if len(results) >= 2 else "Want the evidence behind this recommendation?"
    if "couldn't find" in answer.lower() or "could not find" in answer.lower() or "supported evidence" in answer.lower():
        return "Try a related skill, or add more candidate evidence."
    if ai_requested and results:
        return "You can ask for the evidence behind any candidate named here."
    return ""


def _present_response(
    answer: str,
    updates: dict,
    *,
    ai_requested: bool = False,
    ai_status: str = "",
    model: str = "",
    live_research_requested: bool = False,
) -> str:
    sections = []
    if live_research_requested and not ai_requested:
        sections.append("**Research status:** Legacy live research is no longer a primary Scout mode; returned Standard Search results.")
    if ai_requested and ai_status:
        status = ai_status
        if model:
            status = f"{status} Model: `{model}`."
        sections.append(f"**AI status:** {status}")
    sections.append(answer)
    follow_up = _follow_up_for(updates, answer, ai_requested=ai_requested)
    if follow_up:
        sections.append(follow_up)
    return "\n\n".join(sections)


def _provider_failure_status(ai_status: str) -> bool:
    """Only an explicit provider failure state is a Gemini failure."""
    return (ai_status or "").startswith("Company AI failed safely (")


def _provider_failure_fallback(answer: str, code: str) -> tuple[str, str]:
    """Return deterministic text/status that will be persisted in chat."""
    fallback = (answer or "").strip() or (
        "Company AI did not complete safely. No usable AI response was retained; "
        "Standard Search found no additional supported result."
    )
    return fallback, f"Company AI failed safely ({code}); returned Standard Search results."


def _settled_response(
    answer: str,
    updates: dict,
    *,
    ai_requested: bool = False,
    ai_status: str = "",
    model: str = "",
    live_research_requested: bool = False,
) -> str:
    rendered = _present_response(
        answer,
        updates,
        ai_requested=ai_requested,
        ai_status=ai_status,
        model=model,
        live_research_requested=live_research_requested,
    ).strip()
    if rendered:
        return rendered
    # This runs only after processing has settled. It never interprets an
    # intermediate Streamlit rerun as a no-match and never invents a person.
    return "Scout could not format the completed search safely. No candidate data was changed."


def _load_scout_candidates(backend: cloud_db.Backend) -> list[dict]:
    loader = getattr(backend, "list_candidates_for_scout", None)
    return loader() if callable(loader) else backend.list_candidates()


def _hydrate_scout_pool(
    backend: cloud_db.Backend,
    question: str,
    candidates: list[dict],
    context: dict,
    *,
    pool_limit: int = 50,
) -> list[dict]:
    pool = ai_service.scout_candidate_pool(question, candidates, context=context, limit=pool_limit)
    fact_lookup = getattr(backend, "scout_profile_fact_candidate_ids", None)
    if callable(fact_lookup):
        fact_ids = set(fact_lookup(ai_service.scout_prefilter_terms(question, candidates), limit=pool_limit))
        if fact_ids:
            combined = [candidate for candidate in candidates if str(candidate.get("id")) in fact_ids] + pool
            pool = list({str(candidate.get("id")): candidate for candidate in combined}.values())[:pool_limit]
    hydrate = getattr(backend, "hydrate_candidates_for_scout", None)
    if callable(hydrate) and pool:
        hydrate(pool)
    return pool


def _deterministic_search(
    question: str,
    candidates: list[dict],
    *,
    context: dict | None = None,
    role_research_provider=None,
    use_web_role_research: bool | None = False,
) -> tuple[str, dict, list[ai_service.CandidateMatch]]:
    answer, updates = ai_service.answer_with_context(
        question,
        candidates,
        context=context,
        use_web_role_research=use_web_role_research,
        role_research_provider=role_research_provider,
    )
    matches = updates.get("last_results") or []
    terminal_local_intents = {
        "candidate_ambiguity",
        "candidate_not_found",
        "empty_workspace",
        "roster_count",
        "match_count",
        "list_people",
        "one_candidate",
        "greeting",
        "greeting_help",
        "contact_lookup",
    }
    if not matches and updates.get("last_intent") not in terminal_local_intents:
        scout_context = ai_service.build_scout_context(question, candidates)
        matches = scout_context.possible_candidate_matches
        if matches:
            updates["last_intent"] = f"dynamic_{scout_context.action}"
            answer = ai_service._dynamic_candidate_answer(
                scout_context,
                candidates,
                use_web_role_research=use_web_role_research,
                role_research_provider=role_research_provider,
            )
        else:
            candidate_names = [candidate.get("canonical_name", "") for candidate in candidates if candidate.get("canonical_name")]
            plan = plan_query(question, candidate_names)
            matches = ai_service.retrieve_evidence(plan, candidates)
        if matches:
            updates["last_results"] = matches
    return answer, updates, list(matches)


def _compact_evidence(matches: list[ai_service.CandidateMatch], *, limit: int = 5) -> list[dict]:
    """Build the evidence package sent to the AI provider.

    ``PROVIDER_EXCLUDED_FACT_NAMES`` (email, phone) is a hard filter: contact
    PII must never reach an external provider prompt, be logged, or be
    included in usage metadata, even when a candidate has an approved fact
    row for it. Contact questions are answered entirely locally instead --
    see ``ai_service.contact_lookup_answer``.
    """
    evidence = []
    for match in matches[: max(0, min(int(limit), 5))]:
        candidate = match.candidate
        source_evidence = []
        values_by_field: dict[str, set[str]] = {}
        for source in candidate.get("profile_sources") or []:
            source_type = str(source.get("source_type") or "other").replace("_", " ").title()
            filename = str(source.get("original_filename") or "")
            source_label = f"{source_type} - {filename}" if filename else source_type
            for fact in source.get("facts") or []:
                field_name = str(fact.get("field_name") or "")
                value = str(fact.get("extracted_value") or "")
                if not (field_name and value):
                    continue
                if field_name in ai_service.PROVIDER_EXCLUDED_FACT_NAMES:
                    continue
                values_by_field.setdefault(field_name, set()).add(value)
                fact_payload = {
                    "field": field_name,
                    "value": ai_service._sanitize_scout_snippet(value, 220),
                    "source_citation": source_label,
                    "supporting_excerpt": ai_service._sanitize_scout_snippet(fact.get("evidence_excerpt"), 277),
                    "review_status": str(fact.get("review_status") or "pending"),
                    "preferred": bool(fact.get("preferred")),
                    "ai_inferred": bool(fact.get("ai_inferred")),
                }
                if fact_payload not in source_evidence:
                    source_evidence.append(fact_payload)
        conflicts = {
            field_name: sorted(values)
            for field_name, values in values_by_field.items()
            if len(values) > 1
        }
        evidence.append(
            {
                "candidate_name": candidate.get("canonical_name") or "",
                "current_title": candidate.get("current_title") or "",
                "location": candidate.get("location") or "",
                "matched": match.matched,
                "source": match.source,
                "source_citation": f"{candidate.get('canonical_name') or 'Candidate'} - {match.source or 'profile evidence'}",
                "supporting_evidence": ai_service._sanitize_scout_snippet(match.evidence, 280),
                "source_evidence": source_evidence[:16],
                "conflicting_source_values": conflicts,
                "match_strength": match.match_strength,
            }
        )
    return evidence


def _ai_shortlist_limit(question: str, updates: dict, matches: list[ai_service.CandidateMatch]) -> int:
    """Keep final-answer evidence small while respecting explicit top-N requests."""
    intent = str(updates.get("last_intent") or "")
    if intent in {"exact_candidate_lookup", "candidate_location", "candidate_skills", "candidate_education", "why_choose", "candidate_evidence"}:
        return min(1, len(matches))
    if intent == "candidate_comparison":
        return min(2, len(matches))
    requested = updates.get("last_result_limit")
    if isinstance(requested, int):
        return min(max(requested, 1), 5, len(matches))
    return min(3, len(matches))


def _attach_match_profile_sources(
    backend: cloud_db.Backend,
    matches: list[ai_service.CandidateMatch],
    *,
    approved_only: bool,
) -> None:
    load_profile_sources = getattr(backend, "list_profile_sources_for_candidates", None)
    if not callable(load_profile_sources) or not matches:
        return
    candidate_ids = list(dict.fromkeys(
        match.candidate.get("id")
        for match in matches
        if match.candidate.get("id") is not None
    ))
    profile_sources = load_profile_sources(candidate_ids, approved_only=approved_only)
    for match in matches:
        match.candidate["profile_sources"] = profile_sources.get(str(match.candidate.get("id")), [])


def _ai_request_action(intent: str) -> str:
    return "ai_match" if intent in {
        "role_fit_search",
        "superlative_candidate_query",
        "weakest_candidate_query",
        "candidate_comparison",
    } else "ai_chat"


def _looks_incomplete_ai_answer(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return True
    if stripped[-1:] in ".!?)":
        return False
    words = stripped.split()
    dangling_words = {"a", "an", "the", "and", "or", "for", "to", "with", "of", "is", "are", "as", "in", "on"}
    return len(words) < 18 or words[-1].lower().strip(",:;") in dangling_words


def _role_research_ai_status(updates: dict) -> str:
    research = updates.get("last_role_criteria")
    if research is None:
        return ""
    if getattr(research, "web_used", False):
        return "Live role research was used, then matched against roster evidence."
    if getattr(research, "fallback_used", False):
        return "Live web research was unavailable; built-in fallback criteria were matched against roster evidence."
    return "Company AI generated role criteria, then matched against roster evidence."


def _standard_search_notice(question: str, updates: dict) -> str:
    research = updates.get("last_role_criteria")
    if research is None:
        return ""
    if getattr(research, "web_used", False):
        return ""
    lowered = (question or "").lower()
    if not any(term in lowered for term in ("internet", "web", "current requirement", "live research", "requirements for")):
        return ""
    return (
        "Standard Search does not use AI or live web research. "
        "I can still match the roster using built-in fallback role criteria. "
        "Switch to AI Scout for live role research."
    )


def _ai_scout_caption(ai_configured: bool, role_research_provider: object | None) -> str:
    if not ai_configured:
        return "AI Scout: company Gemini off."
    status = web_research.role_research_status(company_gemini_available=role_research_provider is not None)
    reason = str(status.get("reason") or "")
    if reason == "live role research available":
        return "AI Scout: company Gemini on; live role research available."
    if reason.startswith("AI-generated"):
        return "AI Scout: company Gemini on; AI-generated role criteria available; live web unavailable."
    return "AI Scout: company Gemini on; fallback role criteria only."


def render(backend: cloud_db.Backend, *, reviewer: bool = False) -> None:
    st.title("Scout")
    st.caption("Search tenant-scoped candidate evidence with deterministic search or company AI Scout.")
    st.markdown(mascot_svg(52), unsafe_allow_html=True)
    status = backend.ai_provider_status()
    ai_configured = bool(status.configured)
    role_research_provider = None

    candidates = _load_scout_candidates(backend)
    request_company_id = str(getattr(backend, "tenant_id", "") or "")
    request_user_id = str(getattr(backend, "actor_user_id", "") or "")
    chat = auth.get_workspace_state(request_user_id, request_company_id, "sme_chat", [])
    if not isinstance(chat, list):
        chat = []
    auth.set_workspace_state(request_user_id, request_company_id, "sme_chat", chat)
    input_nonce = int(auth.get_workspace_state(request_user_id, request_company_id, "sme_chat_input_nonce", 0))
    for item in chat:
        with st.chat_message(item["role"]):
            st.markdown(item["content"])

    st.caption("Tip: clear the conversation before a new test.")
    control_cols = st.columns([3, 1])
    with control_cols[0]:
        mode_key = auth.workspace_state_key(request_user_id, request_company_id, "sme_scout_mode")
        saved_mode = auth.get_workspace_state(request_user_id, request_company_id, "sme_scout_mode", "Standard Search")
        if saved_mode not in {"Standard Search", "AI Scout"}:
            saved_mode = "Standard Search"
        mode = st.segmented_control(
            "Mode",
            ["Standard Search", "AI Scout"],
            default=saved_mode,
            key=mode_key,
        )
    with control_cols[1]:
        if st.button("Clear conversation", width="stretch"):
            for key in (
                "sme_chat",
                "last_user_query",
                "last_intent",
                "last_role_query",
                "last_results",
                "last_role_criteria",
                "last_recommendation",
                "last_comparison",
                "last_result_ids",
                "last_ranked_candidate_ids",
                "selected_candidate_ids",
                "last_ambiguous_candidate_ids",
                "last_requested_role",
                "last_result_limit",
            ):
                auth.pop_workspace_state(request_user_id, request_company_id, key)
            auth.set_workspace_state(request_user_id, request_company_id, "sme_chat", [])
            auth.set_workspace_state(request_user_id, request_company_id, "sme_chat_input_nonce", input_nonce + 1)
            st.rerun()
    include_pending_sources = False
    if reviewer:
        include_pending_sources = st.checkbox("Include pending source facts in this review", value=False)
    if mode == "Standard Search":
        st.caption("Standard Search: no AI, roster evidence only.")
    else:
        role_research_provider = backend.runtime_gemini_provider() if ai_configured and candidates else None
        st.caption(_ai_scout_caption(ai_configured, role_research_provider))
    if mode == "AI Scout":
        if ai_configured:
            model_label = status.chat_model or "configured model"
            st.caption(f"Company AI configured. Scout/chat model: {model_label}.")
        else:
            st.caption("Company AI unavailable. AI Scout will use Standard Search results.")
    question = st.chat_input("Ask Scout about candidates", key=f"sme_chat_input_{input_nonce}")
    if question:
        request_started_at = time.perf_counter()
        chat.append({"role": "user", "content": question})
        auth.set_workspace_state(request_user_id, request_company_id, "sme_chat", chat)
        context = {
            key: auth.get_workspace_state(request_user_id, request_company_id, key)
            for key in (
                "last_user_query", "last_intent", "last_role_query", "last_results", "last_role_criteria",
                "last_recommendation", "last_comparison", "last_result_ids", "last_ranked_candidate_ids",
                "selected_candidate_ids", "last_ambiguous_candidate_ids", "last_requested_role", "last_result_limit",
            )
        }
        try:
            with st.spinner("Scout is reviewing candidate evidence…"):
                ai_mode = mode == "AI Scout"
                search_hash = request_fingerprint(
                    request_company_id,
                    request_user_id,
                    "search",
                    question.strip().lower(),
                    [(candidate.get("id"), candidate.get("updated_at")) for candidate in candidates],
                )
                search_decision = _consume_request_budget(backend, "search", search_hash)
                if not search_decision.allowed:
                    st.warning(f"Search limit reached. Try again in about {search_decision.retry_after_seconds} seconds.")
                    return
                _hydrate_scout_pool(backend, question, candidates, context)
                answer, updates, matches = _deterministic_search(
                    question,
                    candidates,
                    context=context,
                    role_research_provider=role_research_provider if ai_mode else None,
                    use_web_role_research=_deployment_role_research_requested(question, ai_mode=ai_mode),
                )
                standard_notice = "" if ai_mode else _standard_search_notice(question, updates)
                if standard_notice and standard_notice not in answer:
                    answer = standard_notice + "\n\n" + answer
                ai_status = ""
                model = ""
                provider = role_research_provider
                role_research_ai_status = _role_research_ai_status(updates)
                ai_request_action = _ai_request_action(str(updates.get("last_intent") or ""))
                should_call_ai = ai_mode and bool(matches) and updates.get("last_intent") not in {
                    "roster_count",
                    "list_people",
                    "one_candidate",
                    "greeting",
                    "greeting_help",
                    "unknown_general",
                    "compound_request",
                    # Contact questions are answered entirely from local
                    # candidate fields (ai_service.contact_lookup_answer) and
                    # must never trigger a provider call with contact PII.
                    "contact_lookup",
                    "candidate_ambiguity",
                    "empty_workspace",
                    "match_count",
                    "exact_candidate_lookup",
                    "candidate_location",
                    "candidate_skills",
                    "candidate_education",
                    "candidate_evidence",
                } and not role_research_ai_status
                if should_call_ai:
                    if provider is None:
                        ai_status = "Company AI is unavailable; returned Standard Search results."
                    else:
                        model = provider.chat_model
                        try:
                            _attach_match_profile_sources(
                                backend,
                                matches,
                                approved_only=not include_pending_sources,
                            )
                            evidence = _compact_evidence(matches, limit=_ai_shortlist_limit(question, updates, matches))
                            if evidence:
                                ai_hash = request_fingerprint(
                                    request_company_id,
                                    request_user_id,
                                    model,
                                    question.strip(),
                                    evidence,
                                )
                                cached_answer = (
                                    governor.get_cached(request_company_id, request_user_id, ai_request_action, ai_hash)
                                    if request_company_id and request_user_id
                                    else None
                                )
                                if cached_answer is not None:
                                    ai_answer = str(cached_answer)
                                    ai_status = "Reused a tenant-scoped cached answer; no provider request was made."
                                else:
                                    ai_decision = _consume_request_budget(backend, ai_request_action, ai_hash)
                                    if not ai_decision.allowed:
                                        ai_status = f"Company AI usage limit reached; try again in about {ai_decision.retry_after_seconds} seconds. Standard Search results are shown."
                                        ai_answer = ""
                                    elif ai_decision.duplicate:
                                        ai_status = "An identical AI request is already being processed; Standard Search results are shown until that result is available."
                                        ai_answer = ""
                                    else:
                                        ai_answer = provider.scout_answer(question, evidence)
                                        if ai_answer and not _looks_incomplete_ai_answer(ai_answer) and request_company_id and request_user_id:
                                            governor.set_cached(
                                                request_company_id,
                                                request_user_id,
                                                ai_request_action,
                                                ai_hash,
                                                ai_answer,
                                                ttl_seconds=300,
                                            )
                                if ai_answer:
                                    if _looks_incomplete_ai_answer(ai_answer):
                                        ai_status = "Company AI returned incomplete text; returned Standard Search results."
                                    elif not ai_status.startswith("Reused"):
                                        answer = ai_answer
                                        ai_status = "Company AI answered using only the supplied candidate evidence."
                                    else:
                                        answer = ai_answer
                                else:
                                    if not ai_status:
                                        ai_status = "Company AI returned no usable text; returned Standard Search results."
                        except ProviderFailure as exc:
                            st.warning(f"AI Scout could not complete safely: {safe_failure_message(exc.code)} Standard Search results are shown.")
                            answer, ai_status = _provider_failure_fallback(answer, exc.code)
                elif mode == "AI Scout" and role_research_ai_status:
                    ai_status = role_research_ai_status
            backend.record_usage_event(
                f"{ai_request_action}_request",
                metadata={
                    "provider": "gemini" if mode == "AI Scout" and provider is not None else "deterministic",
                    "model": model,
                    "success": not _provider_failure_status(ai_status) and "limit reached" not in ai_status.lower(),
                    "fallback_category": ai_status,
                    "cached": ai_status.startswith("Reused"),
                    "rate_limited": "limit reached" in ai_status.lower(),
                    "latency_ms": round((time.perf_counter() - request_started_at) * 1000),
                    "result_count": len(updates.get("last_results") or matches or []),
                    "prompt_tokens": None,
                    "completion_tokens": None,
                    "total_tokens": None,
                },
            )
            for key, value in updates.items():
                auth.set_workspace_state(request_user_id, request_company_id, key, value)
            chat.append({
                "role": "assistant",
                "content": _settled_response(answer, updates, ai_requested=bool(ai_status), ai_status=ai_status, model=model),
            })
            auth.set_workspace_state(request_user_id, request_company_id, "sme_chat", chat)
            st.rerun()
        except Exception as exc:
            st.error(safe_error(exc, action="Scout search"))
