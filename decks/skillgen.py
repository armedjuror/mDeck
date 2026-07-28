"""Tailored SKILL.md generation.

Turns a user's onboarding answers into a Claude Agent Skill (a SKILL.md file
with YAML frontmatter + body). Uses the Anthropic Messages API when
``ANTHROPIC_API_KEY`` is configured, and falls back to deterministic template
assembly otherwise (or on any API error) so onboarding always works — including
on self-hosted installs with no key.

Mirrors the external-API convention of ``decks/email_backend.py``: read the key
from settings, wrap the call in try/except, and degrade gracefully.
"""

import re

import requests
from django.conf import settings
from django.utils.text import slugify

ANTHROPIC_URL = 'https://api.anthropic.com/v1/messages'


# ── Shared slide-format authority (imported lazily to avoid circular imports) ──

def _slide_rules():
    """The strict slide-format rules, without the trailing ``{resource}`` block.

    Reuses ``_SLIDE_PROMPT_TEMPLATE`` from ``decks.api`` so the rules embedded in
    every generated skill stay in lock-step with the MCP prompt. We slice off the
    ``── RESOURCE ──`` tail (the ``{resource}`` placeholder) and never call
    ``.format()`` — the template is full of literal ``{`` / ``}`` from LaTeX.
    """
    from decks.api import _SLIDE_PROMPT_TEMPLATE
    return _SLIDE_PROMPT_TEMPLATE.split('── RESOURCE')[0].rstrip()


def _slide_example():
    """The worked markdown example (``_SLIDE_TEMPLATE`` from ``decks.views``)."""
    from decks.views import _SLIDE_TEMPLATE
    return _SLIDE_TEMPLATE


# mDeck MCP tool contract, referenced in the "automate" usage section. Names match
# ``decks/api.py`` ``_mcp_tools_schema()``.
_MCP_TOOLS = """\
- create_deck: create a new deck with a title + full markdown content
- update_deck: replace an existing deck's content (use its slug)
- append_slide: add one slide to the end of a deck (markdown only, no ---)
- get_deck: read a deck's full content and metadata
- list_decks: list all your decks
- list_categories: list your category tree"""


# ── Answer normalisation ──────────────────────────────────────────────────────

_LABELS = [
    ('role',           'Role / what they do'),
    ('subject',        'Subject / domain'),
    ('primary_source', 'Primary source material'),
    ('audience',       'Audience level'),
    ('depth',          'Depth preference'),
    ('tone',           'Tone / style'),
    ('language',       'Language'),
    ('challenges',     'Common challenges'),
    ('notes',          'Other notes'),
]


def _fmt_value(value):
    if isinstance(value, (list, tuple)):
        return ', '.join(str(v).strip() for v in value if str(v).strip())
    return str(value).strip()


def _answers_block(answers):
    """Render the answers dict as a readable ``key: value`` block."""
    lines = []
    for key, label in _LABELS:
        val = _fmt_value(answers.get(key, ''))
        if val:
            lines.append(f'- {label}: {val}')
    return '\n'.join(lines) if lines else '- (no details provided)'


def _is_comprehensive(answers):
    depth = _fmt_value(answers.get('depth', '')).lower()
    # Treat anything that isn't explicitly "brief"/"concise"/"short" as comprehensive.
    return not any(w in depth for w in ('brief', 'concise', 'short', 'summary'))


# ── Public entry point ────────────────────────────────────────────────────────

def generate_skill_md(answers, path, base_url):
    """Return ``(skill_md, source)`` where source is ``'api'`` or ``'fallback'``.

    Never raises: any failure (no key, network error, non-200, refusal, empty
    output) yields the deterministic fallback.
    """
    answers = answers or {}
    path = path if path in ('automate', 'no_setup') else 'automate'

    if not settings.ANTHROPIC_API_KEY:
        return _assemble_fallback(answers, path, base_url), 'fallback'

    try:
        text = _call_anthropic(answers, path, base_url)
        if text and text.strip():
            return text.strip(), 'api'
    except (requests.RequestException, ValueError, KeyError, TypeError):
        pass
    return _assemble_fallback(answers, path, base_url), 'fallback'


def _call_anthropic(answers, path, base_url):
    """Single blocking, non-streaming Messages API call. Returns text or raises."""
    system = (
        "You generate a valid Claude Agent Skill file (SKILL.md). "
        "Output ONLY the file contents: YAML frontmatter with `name` and "
        "`description`, then the markdown body. No preamble, no closing remarks, "
        "and do NOT wrap the output in a code fence.\n\n"
        "The skill teaches Claude to author slide decks for mDeck (a markdown "
        "slide tool). Embed these immutable slide-format rules verbatim in the "
        "skill body so they never drift:\n\n"
        f"{_slide_rules()}\n\n"
        "A worked markdown example to include:\n\n"
        f"{_slide_example()}\n\n"
        "The mDeck MCP tools available (for the 'automate' path):\n"
        f"{_MCP_TOOLS}\n"
    )

    if path == 'automate':
        path_instruction = (
            "TARGET PATH: automate. The user has connected the mDeck MCP server, "
            "so the skill should instruct Claude to write decks directly into "
            f"mDeck by calling the MCP tools (create_deck / append_slide / "
            f"update_deck). The mDeck MCP endpoint is {base_url}/api/mcp/."
        )
    else:
        path_instruction = (
            "TARGET PATH: no_setup. The user will paste this into any AI along "
            "with their source material and copy the resulting markdown back into "
            "the mDeck editor. The skill should instruct the AI to output ONLY raw "
            "mDeck markdown (slides separated by --- on its own line) with no MCP "
            "tool use."
        )

    user_msg = (
        "Create a tailored SKILL.md for this user, personalised to their answers "
        "below. Honour their depth preference (comprehensive with worked steps vs "
        "brief), tone, and language. Include a short worked example in THEIR "
        "subject/domain, and a clear 'How to use this skill' section appropriate "
        "to the target path.\n\n"
        f"{path_instruction}\n\n"
        "USER ANSWERS:\n"
        f"{_answers_block(answers)}\n"
    )

    resp = requests.post(
        ANTHROPIC_URL,
        headers={
            'x-api-key': settings.ANTHROPIC_API_KEY,
            'anthropic-version': '2023-06-01',
            'content-type': 'application/json',
        },
        json={
            # NOTE: no temperature / top_p / top_k / budget_tokens — all 400 on
            # Opus 4.8. Thinking omitted (runs without thinking; faster for this
            # bounded one-shot generation).
            'model': settings.ANTHROPIC_MODEL,
            'max_tokens': 8192,
            'system': system,
            'messages': [{'role': 'user', 'content': user_msg}],
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise ValueError(f'Anthropic API returned {resp.status_code}')

    data = resp.json()
    if data.get('stop_reason') == 'refusal':
        raise ValueError('Anthropic API refused the request')

    parts = [b.get('text', '') for b in data.get('content', []) if b.get('type') == 'text']
    text = ''.join(parts).strip()
    # Defensive: strip an accidental wrapping code fence if the model added one.
    text = re.sub(r'^```[a-zA-Z]*\n', '', text)
    text = re.sub(r'\n```$', '', text)
    return text


# ── Deterministic fallback ────────────────────────────────────────────────────

def _assemble_fallback(answers, path, base_url):
    """Byte-stable SKILL.md assembled from the answers — no network."""
    role = _fmt_value(answers.get('role', '')) or 'educator'
    subject = _fmt_value(answers.get('subject', '')) or 'your subject'
    audience = _fmt_value(answers.get('audience', ''))
    tone = _fmt_value(answers.get('tone', ''))
    language = _fmt_value(answers.get('language', '')) or 'English'
    challenges = _fmt_value(answers.get('challenges', ''))
    notes = _fmt_value(answers.get('notes', ''))
    comprehensive = _is_comprehensive(answers)

    name = slugify(f'mdeck-slides-{subject}')[:60] or 'mdeck-slides'
    depth_phrase = (
        'comprehensive, step-by-step decks that explain everything intuitively'
        if comprehensive else
        'concise, focused decks that stick to the essentials'
    )
    description = (
        f'Generate mDeck markdown slide decks for a {role} teaching {subject} — '
        f'{depth_phrase}.'
    )

    # Depth guidance for the body.
    if comprehensive:
        depth_guidance = (
            "- Be COMPREHENSIVE, not brief. Break every concept into clear steps.\n"
            "- Explain each idea in a simple, intuitive way before moving on.\n"
            "- Add a worked example or step-by-step derivation where it helps.\n"
            "- Prefer more slides, each focused on one small idea, over dense slides."
        )
    else:
        depth_guidance = (
            "- Keep it BRIEF and focused — cover the key points, skip the padding.\n"
            "- One tight idea per slide; prefer bullets over prose.\n"
            "- Include only the most important example per concept."
        )

    who = [f'- Built for a **{role}**' + (f' teaching **{subject}**' if subject else '') + '.']
    if audience:
        who.append(f'- Audience level: {audience}.')
    if tone:
        who.append(f'- Tone/style: {tone}.')
    who.append(f'- Language: {language}.')
    if challenges:
        who.append(f'- Watch out for these known pain points: {challenges}.')
    if notes:
        who.append(f'- Extra context from the user: {notes}.')
    who_block = '\n'.join(who)

    if path == 'automate':
        how_to_use = (
            "## How to use this skill\n\n"
            "You are connected to the mDeck MCP server, so you can write decks "
            "directly into mDeck.\n\n"
            "1. Ask the user for their source material (a chapter PDF, notes, or a "
            "topic) if they haven't provided it.\n"
            "2. Turn it into an mDeck deck following the slide-format rules below.\n"
            "3. Create the deck by calling `create_deck` with a title and the full "
            "markdown `content`. Use `append_slide` to add slides and "
            "`update_deck` to revise.\n\n"
            f"mDeck MCP endpoint: `{base_url}/api/mcp/`\n\n"
            "Available tools:\n"
            f"{_MCP_TOOLS}\n"
        )
    else:
        how_to_use = (
            "## How to use this skill\n\n"
            "1. Paste this skill into your AI (or its project/custom-instructions), "
            "then attach your source material — a chapter PDF, notes, or a topic.\n"
            "2. The AI turns it into an mDeck deck following the slide-format rules "
            "below.\n"
            "3. Output ONLY the raw mDeck markdown (slides separated by `---` on "
            "its own line). Copy it, open a new deck in the mDeck editor, and paste "
            "it in.\n"
        )

    example = (
        f"## Worked example ({subject})\n\n"
        "Follow the structure of this template exactly. Adapt the content to the "
        f"user's material on {subject}:\n\n"
        f"{_slide_example()}\n"
    )

    return f"""---
name: {name}
description: {description}
---

# mDeck slide generator

This skill helps you turn source material into clean mDeck slide decks, tailored
for the person below.

## Who this is for

{who_block}

## Style & depth

{depth_guidance}
- Write in {language}.

{how_to_use}
## Slide-format rules (follow exactly)

{_slide_rules()}

{example}"""
