"""The interactor supports both natural-language creation and explicit commands from a single source of truth."""
from pathlib import Path
import re

from ancor.prompt_loader import load_interactor_prompt


ROOT = Path(__file__).parents[1]
_CJK_RE = re.compile(r'[\u4e00-\u9fff]')


def test_ancor_is_the_only_interactor_role_skill_and_uses_single_source_of_truth():
    skill = (ROOT / 'ancor/assets/skills/ancor/SKILL.md').read_text(encoding='utf-8')
    standard = (ROOT / 'ancor/assets/skills/ancor/references/REQUEST_STANDARD.md').read_text(encoding='utf-8')
    web_prompt = load_interactor_prompt('web')
    native_prompt = load_interactor_prompt('native')

    assert not (ROOT / 'skills/ancor-interactor/SKILL.md').exists()
    assert 'name: ancor' in skill
    assert 'references/ROLE.md' in skill

    for prompt in (web_prompt, native_prompt):
        assert 'If the user explicitly asks you to do substantial work yourself, do it directly' in prompt
        assert 'otherwise turn substantial or sustained work into a formal ANCOR request' in prompt
        assert '`/ancor create` is an optional explicit shortcut, not a gate' in prompt
        assert 'Request content must be self-contained' in prompt

    assert 'stable commitment boundary' in standard
    assert 'exact source, destination, mount, workspace, and artifact paths' in standard
    assert 'Context must not become a chronological progress report' in standard
    assert 'Request content must be self-contained' in standard


def test_drafting_keeps_implementation_gates_out_of_requests():
    for entry in ('web', 'native'):
        prompt = load_interactor_prompt(entry)
        assert 'Before proposing creation or revision' in prompt
        assert 'remove it rather than moving it to another field' in prompt
        assert 'visibility into every unrelated job' in prompt


def test_interactor_command_surface_is_intentionally_small():
    skill = (ROOT / 'ancor/assets/skills/ancor/SKILL.md').read_text(encoding='utf-8')
    web_prompt = load_interactor_prompt('web')
    for command in ('/ancor create', '/ancor revise', '/ancor list', '`/ancor`',
                    '/ancor show', '/ancor answer', '/ancor accept', '/ancor help'):
        assert command in skill
        assert command in web_prompt
    assert 'no flat `/ancor-create` command' in web_prompt
    assert 'no `/ancor changes` command' in web_prompt


def test_bare_ancor_ranks_user_actions_by_value():
    for entry in ('web', 'native'):
        prompt = load_interactor_prompt(entry).split('## /ancor\n', 1)[1].split('## /ancor list', 1)[0]
        assert 'use it as an action inbox, not a project inventory' in prompt
        assert 'Do not show requests that are running normally' in prompt
        assert '`⏳` Open question or decision blocking active work' in prompt
        assert '`🟠` Request blocked because the user must supply input' in prompt
        assert '`🔵` Delivery awaiting final acceptance' in prompt
        assert '`📝` Unconfirmed request draft' in prompt
        assert 'Rank all action types together' in prompt
        assert 'read the relevant result or question before ranking' in prompt
        assert 'to break ties' in prompt
        assert 'single most worthwhile action' in prompt
        assert 'move past items already covered' in prompt
        assert '`/ancor list` remains the exhaustive view' in prompt


def test_create_requires_intake_and_material_clarification_before_drafting():
    prompt = load_interactor_prompt('web')
    assert 'Request creation may start from an explicit `/ancor create` invocation or directly from clear everyday language' in prompt
    assert 'Do not require the slash command' in prompt
    assert '### Intake gate' in prompt
    assert 'Ask the user concise, high-value questions before drafting' in prompt
    assert 'Do not draft or call `ancor_change_propose` while a material ambiguity remains' in prompt
    assert '`ancor_request_accept_propose`' in prompt
    assert '`ancor_signal_propose`' in prompt
    assert '`ancor_get_context' not in prompt
    assert 'Native `clarify` remains reserved for the final formal proposal' not in prompt


def test_confirmation_delivery_is_entry_point_specific():
    web_prompt = load_interactor_prompt('web')
    native_prompt = load_interactor_prompt('native')
    assert 'awaiting_web_confirmation' in web_prompt
    assert 'Never claim a proposal has committed before the Web records confirmation.' in web_prompt
    assert 'Follow the returned Web review path for explicit human confirmation.' in native_prompt
    assert 'ancor_task_' not in web_prompt
    assert 'ancor_task_' not in native_prompt


def test_signal_guidance_requires_brief_factual_non_prescriptive_messages():
    skill = (ROOT / 'ancor/assets/skills/ancor/SKILL.md').read_text(encoding='utf-8')
    web_prompt = load_interactor_prompt('web')
    native_prompt = load_interactor_prompt('native')

    for text in (skill, web_prompt, native_prompt):
        assert 'do not prescribe fixes' in text.lower()
        assert 'superseded drafts' in text.lower()
    for text in (skill, native_prompt):
        assert 'do not cite or quote `skill.md`' in text.lower()
        assert 'not a trivial yes/no question' in text.lower()
        assert 'file://` scheme' in text.lower()
        assert 'repeat steps 3–4' in text.lower()


def test_all_packaged_prompts_and_skills_are_english_only():
    files = [
        *(ROOT / 'ancor/prompts').rglob('*.md'),
        *(ROOT / 'ancor/assets/skills').rglob('*.md'),
    ]
    assert files
    for path in files:
        text = path.read_text(encoding='utf-8')
        assert not _CJK_RE.search(text), f'Non-English CJK text found in {path}'
