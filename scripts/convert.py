#!/usr/bin/env python3
"""
RST to Markdown converter for Robot Framework User Guide.

This converter handles Robot Framework-specific RST constructs including:
- Custom roles: :setting:, :option:, :name:, :file:, :codesc:
- Sourcecode directives with language specifications (399 instances)
- reST admonitions (note, warning, tip, etc.) (211 instances)
- Cross-references and link targets (280 definitions, 1630 references)
- Tables (grid and simple formats) (19 instances)
- Figures and images (13 instances)

Usage:
    python convert.py [--single FILE] [--output DIR] [--dry-run]

Examples:
    python convert.py                           # Convert all files
    python convert.py --single Introduction.rst # Convert single file
    python convert.py --dry-run                 # Preview without writing
"""

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Dict, List, Tuple

from codespan_mask import mask_code_spans, restore_code_spans
from rfug_env import rst_source


@dataclass
class ConversionStats:
    """Track conversion statistics."""
    files_processed: int = 0
    custom_roles_converted: int = 0
    code_blocks_converted: int = 0
    admonitions_converted: int = 0
    cross_refs_converted: int = 0
    tables_converted: int = 0
    simple_tables_converted: int = 0
    figures_converted: int = 0
    literal_blocks_converted: int = 0
    raw_html_blocks_dedented: int = 0
    warnings: List[str] = field(default_factory=list)


class RstToMarkdownConverter:
    """Convert Robot Framework RST documentation to MkDocs Markdown."""

    # Source and target directories
    SOURCE_DIR = rst_source(Path(__file__).parent.parent.parent / "userguide" / "src")
    TARGET_DIR = Path(__file__).parent.parent / "docs"

    # RST section level characters (in order of nesting as used in RF docs)
    SECTION_CHARS = ['=', '-', '~', '^', '"', "'", '`']

    # Known RST role names defined in userguide/src/roles.rst (plus standard roles).
    # Used for postfix-form `text`:role: handling and bounded role-stripping.
    KNOWN_ROLES = (
        'setting', 'name', 'option', 'file', 'codesc', 'opt',
        'code', 'literal', 'emphasis', 'strong', 'ref',
    )

    # Custom roles are NOT converted to attr_list markup inline (that markup is
    # mangled by later cross-ref/heading passes). Instead each role is emitted as
    # a compact, markdown-inert Private-Use-Area placeholder that survives every
    # downstream pass; render_roles.py (final fix script) renders it to the
    # attr_list carrier. ROLE_CHAR maps a role name to its single-char code.
    # `:opt:` is an alias of option. render_roles.py owns char -> carrier/class.
    ROLE_CHAR = {
        'setting': 's',
        'name':    'n',
        'option':  'o',
        'opt':     'o',   # alias of option
        'file':    'f',
        'codesc':  'c',
    }
    # Placeholder delimiters + a backtick sentinel (so codesc content containing
    # backticks carries no literal backtick through the pipeline). Private Use
    # Area code points, inert to every ASCII markup regex in the pipeline.
    ROLE_PH_OPEN = chr(0xE000)
    ROLE_PH_CLOSE = chr(0xE001)
    ROLE_BACKTICK = chr(0xE002)
    ROLE_PH_SEP = chr(0xE003)     # separates role char from content (breaks word_ refs)
    ROLE_UNDERSCORE = chr(0xE004) # content underscores (inert to bare/anon ref passes)
    ROLE_FILLER = chr(0xE005)     # length-preserving pad (keeps table column offsets)

    # Admonition mappings: RST directive -> MkDocs admonition type
    ADMONITION_TYPES = {
        'note': 'note',
        'warning': 'warning',
        'tip': 'tip',
        'important': 'important',
        'caution': 'warning',
        'danger': 'danger',
        'attention': 'warning',
        'hint': 'tip',
        'error': 'danger',
    }

    # Language mapping for code blocks
    LANG_MAP = {
        'robotframework': 'robotframework',
        'robot': 'robotframework',
        'rest': 'rst',
        'bash': 'bash',
        'shell': 'bash',
        'console': 'bash',
        'python': 'python',
        'java': 'java',
        'xml': 'xml',
        'html': 'html',
        'json': 'json',
        'none': '',
        'text': 'text',
    }

    def __init__(self, source_dir: Optional[Path] = None, target_dir: Optional[Path] = None):
        self.source_dir = source_dir or self.SOURCE_DIR
        self.target_dir = target_dir or self.TARGET_DIR
        self.stats = ConversionStats()
        self.anchor_map: Dict[str, str] = {}  # RST label -> MD anchor
        self.link_targets: Dict[str, str] = {}  # Reference name -> URL/anchor
        # Names defined only by an embedded-URI reference (`Name <URL>`_).
        # Kept separate so an explicit `.. _Name:` definition always wins,
        # regardless of the order files happen to be scanned in.
        self.embedded_targets: Dict[str, str] = {}
        # Indirect targets: `.. _A: `B`_` — reference name -> the name it points
        # to (another section/ref). Resolved by following the chain to a section.
        self.indirect_targets: Dict[str, str] = {}
        self.section_chars_seen: List[str] = []  # Track section char order per file

    def reset_file_state(self):
        """Reset per-file state for new file processing."""
        self.section_chars_seen = []
        self.anonymous_targets = []
        self.anonymous_target_index = 0

    def _role_placeholder(self, role: str, inner: str, orig_len: int = 0) -> str:
        """Build the markdown-inert placeholder for a role occurrence.

        Format: PH_OPEN + rolechar + SEP + content [+ FILLER...] + PH_CLOSE.
        Backticks/underscores in content are stored as sentinels so no ref-active
        character travels through the pipeline. When `orig_len` (the length of
        the original `:role:`...`` markup) is given and the content is single
        line, the placeholder is padded to that exact length so table column
        offsets and section-underline lengths are unchanged. render_roles.py
        performs the inverse.
        """
        multiline = '\n' in inner
        # Collapse cross-line content. Roles legitimately wrap across prose line
        # breaks (`Log\nVariables` -> "Log Variables"); a role that wraps across
        # a grid-table cell boundary also captures the `|` borders — drop those
        # (a genuine multi-line role never contains a pipe) so the placeholder is
        # single-line and pipe-free and cannot be split by the grid-table parser.
        if multiline:
            inner = re.sub(r'\s+', ' ', inner.replace('|', ' ')).strip()
        enc = (inner.replace('`', self.ROLE_BACKTICK)
                    .replace('_', self.ROLE_UNDERSCORE))
        ph = (f'{self.ROLE_PH_OPEN}{self.ROLE_CHAR[role]}{self.ROLE_PH_SEP}'
              f'{enc}{self.ROLE_PH_CLOSE}')
        if orig_len and not multiline and len(ph) < orig_len:
            pad = self.ROLE_FILLER * (orig_len - len(ph))
            ph = (f'{self.ROLE_PH_OPEN}{self.ROLE_CHAR[role]}{self.ROLE_PH_SEP}'
                  f'{enc}{pad}{self.ROLE_PH_CLOSE}')
        return ph

    def convert_custom_roles(self, content: str) -> str:
        """
        Convert Robot Framework custom roles to inert role placeholders.

        Each semantic role becomes a Private-Use-Area placeholder carrying its
        role code and content; render_roles.py (final pass) renders it to the
        attr_list carrier (e.g. *Library*{.setting}, `--output`{.option}). This
        keeps the attr_list markup away from every intermediate pass.
        - :setting:`Library`, :option:`--output`, :name:`Log`, :file:`output.xml`
        - :codesc:`\\n`   (escape-aware capture; backticks preserved)
        """
        for role in self.ROLE_CHAR:
            # Escape-aware capture so codesc content containing escaped backticks
            # (\`) is captured whole rather than truncated at the first backtick.
            pattern = rf':{role}:`((?:\\.|[^`])+)`'

            def replace_role(match, r=role):
                inner = match.group(1)
                if r == 'codesc':
                    # RST-unescape: a backslash escapes the following character,
                    # so `\X` -> `X` (`\\`->`\`, `\ `->space, `` \` ``->backtick,
                    # `\\n`->`\n`). Fixes visible backslashes like `\ |\ ` and the
                    # doubled `\\`/`\\n`/`\\r\\n` in the escaping/OS-variable tables.
                    inner = re.sub(r'\\(.)', r'\1', inner)
                self.stats.custom_roles_converted += 1
                return self._role_placeholder(r, inner, orig_len=len(match.group(0)))

            content = re.sub(pattern, replace_role, content)

        # Also handle standard RST roles
        content = re.sub(r':strong:`([^`]+)`', r'**\1**', content)
        content = re.sub(r':emphasis:`([^`]+)`', r'*\1*', content)
        content = re.sub(r':literal:`([^`]+)`', r'`\1`', content)
        content = re.sub(r':code:`([^`]+)`', r'`\1`', content)
        content = re.sub(r':ref:`([^`]+)`', r'[\1](#\1)', content)

        return content

    def convert_postfix_roles(self, content: str) -> str:
        """
        Convert RST postfix-form roles `text`:role: to Markdown.

        RST also allows the postfix form for inline roles (for example
        `[Tags]`:setting:). Restricted to known role names so URL schemes
        like ``http:`` or ``mailto:`` are never matched. Skipped inside
        fenced code blocks.
        """
        roles_alt = '|'.join(re.escape(r) for r in self.KNOWN_ROLES)
        pattern = re.compile(
            rf'`([^`\n]+)`:({roles_alt}):',
            re.DOTALL,
        )

        def transform(text: str) -> str:
            def repl(match):
                inner, role = match.group(1), match.group(2)
                self.stats.custom_roles_converted += 1
                if role in self.ROLE_CHAR:
                    if role == 'codesc':
                        inner = inner.replace(r'\`', '`')
                    return self._role_placeholder(role, inner, orig_len=len(match.group(0)))
                # Non-semantic roles (code/literal/emphasis/strong/ref): bare code
                return f'`{inner}`'
            return pattern.sub(repl, text)

        return self._apply_outside_fences(content, transform)

    def convert_inline_code(self, content: str) -> str:
        """
        Convert RST inline literals to Markdown code.

        RST: ``code``
        MD:  `code`
        """
        # Double backticks to single backticks. The character class excludes
        # newlines so the match cannot span paragraphs and accidentally swallow
        # backtick-underlined RST headings (issue #6 root cause).
        content = re.sub(r'``([^`\n]+)``', r'`\1`', content)
        return content

    def convert_admonitions(self, content: str) -> str:
        """
        Convert RST admonitions to MkDocs format.

        RST:
            .. note:: This is a note.

            .. warning::
               Multi-line warning
               content here.

        MkDocs:
            !!! note
                This is a note.

            !!! warning
                Multi-line warning
                content here.
        """
        for rst_type, mkdocs_type in self.ADMONITION_TYPES.items():
            # Pattern 1: Block admonition with content on following lines only
            # .. type::
            #    content here
            #    (blank lines are captured too so MULTI-PARAGRAPH admonitions are
            #    fully consumed — a bare `(?:[ \t]+[^\n]*\n)+` stopped at the first
            #    blank line, leaving paragraphs 2+ at their RST indent to render as
            #    a code block. The blank-line alternative is guarded by a lookahead
            #    for a following indented line so the capture still ends at the
            #    blank line that precedes the next (column-0) block.)
            block_pattern = rf'\.\.\s+{rst_type}::\s*\n((?:[ \t]+[^\n]*\n|[ \t]*\n(?=[ \t]+\S))+)'

            def replace_block(match, mtype=mkdocs_type):
                text = match.group(1)
                self.stats.admonitions_converted += 1
                return self._format_admonition(mtype, text)

            content = re.sub(block_pattern, replace_block, content)

            # Pattern 2: Inline admonition - content starts on same line, may continue
            # .. type:: content here
            #           more content (indented continuation)
            # Internal blank lines are captured (guarded by a lookahead for a
            # following indented line) so MULTI-PARAGRAPH inline admonitions are
            # fully consumed; without it paragraphs 2+ kept their RST indent and
            # rendered as a code block inside the note.
            inline_pattern = rf'\.\.\s+{rst_type}::\s+([^\n]*(?:\n[ \t]+[^\n]*|\n[ \t]*(?=\n[ \t]+\S))*)'

            def replace_inline(match, mtype=mkdocs_type):
                text = match.group(1)
                self.stats.admonitions_converted += 1
                return self._format_admonition(mtype, text)

            content = re.sub(inline_pattern, replace_inline, content)

        return content

    def _format_admonition(self, admon_type: str, text: str) -> str:
        """Format admonition content with proper indentation."""
        lines = text.rstrip('\n').split('\n')

        # Find minimum indentation (excluding empty lines and first line)
        min_indent = float('inf')
        for i, line in enumerate(lines):
            if line.strip():
                indent = len(line) - len(line.lstrip())
                # First line might not have indent if it's inline style
                if i == 0:
                    min_indent = 0
                else:
                    min_indent = min(min_indent, indent)

        if min_indent == float('inf'):
            min_indent = 0

        # Re-indent with 4 spaces
        processed_lines = []
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped:
                processed_lines.append('    ' + stripped)
            elif processed_lines:  # Keep empty lines in middle
                processed_lines.append('')

        # Remove trailing empty lines
        while processed_lines and not processed_lines[-1].strip():
            processed_lines.pop()

        return f'!!! {admon_type}\n' + '\n'.join(processed_lines) + '\n'

    @staticmethod
    def _block_fence(body: str) -> str:
        """Return a backtick fence long enough to wrap ``body`` even when the
        body itself contains ``` sequences (e.g. a Markdown example that shows
        embedded code fences). CommonMark requires the outer fence to be longer
        than any run of backticks inside — otherwise the block closes early,
        stranding the following content inside a phantom fence."""
        runs = [len(m) for m in re.findall(r'`{3,}', body)]
        return '`' * max([3] + [r + 1 for r in runs])

    def convert_code_blocks(self, content: str) -> str:
        """
        Convert RST sourcecode/code-block directives to Markdown fenced code blocks.

        RST:
            .. sourcecode:: python

               def example():
                   pass

        MD:
            ```python
            def example():
                pass
            ```
        """
        # Pattern for sourcecode/code-block/code directives
        pattern = r'\.\.\s+(?:sourcecode|code-block|code)::\s*(\w*)\s*\n((?:\s*\n|\s+[^\n]*\n)*)'

        def replace_code_block(match):
            lang = match.group(1).lower().strip() if match.group(1) else ''
            code = match.group(2)

            # Map language if needed
            lang = self.LANG_MAP.get(lang, lang)

            self.stats.code_blocks_converted += 1

            # Find minimum indentation in code block
            lines = code.split('\n')
            min_indent = float('inf')
            for line in lines:
                if line.strip():
                    indent = len(line) - len(line.lstrip())
                    min_indent = min(min_indent, indent)

            if min_indent == float('inf'):
                min_indent = 0

            # Remove the common indentation
            processed_lines = []
            started = False
            for line in lines:
                if line.strip():
                    started = True
                if started:
                    if len(line) >= min_indent:
                        processed_lines.append(line[min_indent:])
                    else:
                        processed_lines.append(line.lstrip())

            # Remove trailing empty lines
            while processed_lines and not processed_lines[-1].strip():
                processed_lines.pop()

            code_content = '\n'.join(processed_lines)

            fence = self._block_fence(code_content)
            # Trailing blank line: the capture regex swallows the RST blank line
            # that separated this block from the following paragraph, so without
            # it the next paragraph is absorbed into the code block's <p> (an
            # invalid <p><div class="highlight">… text</p>). Emit a blank line
            # after the closing fence to restore the separation.
            return f'{fence}{lang}\n{code_content}\n{fence}\n\n'

        content = re.sub(pattern, replace_code_block, content)
        return content

    # Relative target bodies are written for the published User Guide's directory
    # depth, so passing them through verbatim resolves differently depending on
    # how deep the consuming page sits. Map known families to canonical absolute
    # URLs so the link is correct in every layout.
    RELATIVE_TARGET_BASES = {
        '../libraries/': 'https://robotframework.org/robotframework/latest/libraries/',
    }

    def _normalize_target_url(self, url: str) -> str:
        """Return a layout-independent URL for a target body."""
        for prefix, base in self.RELATIVE_TARGET_BASES.items():
            if url.startswith(prefix):
                return base + url[len(prefix):]
        return url

    def extract_link_targets(self, content: str) -> str:
        """
        Extract RST link targets and store them for later reference resolution.

        RST:
            .. _label: URL or
            .. _label:
            __ URL (anonymous)

        Stores mapping for cross-reference conversion.
        """
        # Extract anonymous targets (lines beginning `__ `) in document order.
        # RST pairs `text`__ / word__ references with these targets positionally,
        # so we must capture ALL of them — both `__ URL` and the named-reference
        # form `` __ `Section`_ `` (and `__ Word_`). Previously only URLs were
        # captured, which dropped most targets and made the positional pairing
        # off-by-N (the classic "everything links to the one github issue" bug).
        # Named-ref targets resolve to the section anchor (#slug); the cross-page
        # anchor fixer then points them at the page that owns that section.
        anon_target_pattern = r'^__\s+(\S.*?)\s*$'
        self.anonymous_targets = []
        for m in re.finditer(anon_target_pattern, content, re.MULTILINE):
            val = m.group(1).strip()
            if val.startswith(('http://', 'https://')):
                self.anonymous_targets.append(val)
            else:
                mb = re.match(r'^`(.+)`_+$', val)      # `Section Name`_
                name = mb.group(1) if mb else val.rstrip('_').strip('`')
                self.anonymous_targets.append('#' + self._create_slug(name.strip()))
        self.anonymous_target_index = 0

        # External link targets: .. _name: URL
        # A target body counts as a URL when it carries a scheme, starts with a
        # path prefix (../, ./, /), or is a document reference ending in .html.
        # Relative bodies matter: the standard-library targets are written as
        # `.. _BuiltIn: ../libraries/BuiltIn.html`, and classifying those as
        # internal made every standard-library link collapse into a same-page
        # anchor that resolved to the wrong place instead of the library docs.
        ext_pattern = (
            r'\.\.\s+_([^:]+):\s+'
            r'((?:https?|ftp|mailto):[^\s]+'
            r'|\.{1,2}/[^\s]+'
            r'|/[^\s]+'
            r'|[\w.\-]+\.html?(?:[#?][^\s]*)?)\s*\n'
        )

        for match in re.finditer(ext_pattern, content):
            name = match.group(1).strip()
            url = self._normalize_target_url(match.group(2).strip())
            self.link_targets[name.lower()] = url

        # An embedded-URI reference also *defines* a reusable named target:
        # `JSON <https://json.org>`_ in one file makes a later bare `JSON_` in
        # another file resolve to the same URL, because docutils treats the
        # guide's included files as a single document. Collected separately so
        # explicit targets take precedence at merge time.
        embedded_pattern = r'`([^`<]+?)\s*<((?:https?|ftp|mailto):[^>]+)>`_'
        for match in re.finditer(embedded_pattern, content):
            ename = match.group(1).strip().lower()
            if ename:
                self.embedded_targets.setdefault(ename, match.group(2).strip())

        # Remove link target definitions from content
        content = re.sub(ext_pattern, '', content)

        # Indirect targets: .. _A: `B`_  (A is an alias that points to another
        # named reference / section B — RST "indirect hyperlink target"). These
        # are common on the command-line-options page, where short option labels
        # indirect to the real sections. Capture the chain so `A`_ resolves to
        # B's section anchor instead of a dead same-page #a-slug.
        indirect_pattern = r'\.\.\s+_([^:]+):\s+`([^`]+)`_\s*\n'
        for match in re.finditer(indirect_pattern, content):
            name = match.group(1).strip().lower()
            ref = match.group(2).strip()
            self.indirect_targets[name] = ref
        content = re.sub(indirect_pattern, '', content)

        # Internal anchor targets: .. _label:
        anchor_pattern = r'\.\.\s+_([^:]+):\s*\n(?!\s*https?://)'

        for match in re.finditer(anchor_pattern, content):
            label = match.group(1).strip()
            # Create slug from label
            slug = self._create_slug(label)
            self.anchor_map[label.lower()] = slug

        # Convert internal anchor targets to HTML anchors
        def replace_anchor(match):
            label = match.group(1).strip()
            slug = self._create_slug(label)
            return f'<a id="{slug}"></a>\n'

        content = re.sub(anchor_pattern, replace_anchor, content)

        return content

    def convert_cross_references(self, content: str) -> str:
        """
        Convert RST cross-references to Markdown links.

        RST: `Link Text`_
        MD:  [Link Text](#slug) or [Link Text](url)

        RST: `text <target>`_
        MD:  [text](#slug) or [text](url)

        Fenced code blocks are skipped so Python dunders like ``__init__``
        and other code identifiers are not misinterpreted as RST refs.

        Uses robust fence tracking: this pass runs after convert_sections (no RST
        underlines remain), and the accurate CommonMark tracking keeps anonymous
        references — and their document-global pairing cursor — from being
        stranded inside a phantom fence around nested ```markdown examples.
        """
        return self._apply_outside_fences(content, self._convert_cross_references_text, robust=True)

    def _convert_cross_references_text(self, content: str) -> str:
        # Inline code spans (RST default-role `code`, :literal:/:code:, and the
        # reduced ``literals``) must not be scanned for RST references: an
        # underscore-bearing code token like `number.__abs__()`, `sys.__stdout__`
        # or `__intro__` would otherwise be mis-parsed by the anonymous/named
        # passes below and have a bogus [text](url) injected INSIDE the span, and
        # a `ref`__ resolver can straddle from one span's closing backtick across
        # the prose into the next span. Mask every genuine code span to an inert
        # sentinel before the four reference passes and restore it just before
        # returning (see codespan_mask for the pairing rationale).
        content, _masked_spans = mask_code_spans(content)

        # Pattern for `text <target>`_ style references.
        # Allow one or two trailing underscores so RST embedded-target anonymous
        # references (`text <Target_>`__) are fully consumed and don't leave a
        # stray `_` after the generated link.
        explicit_pattern = r'`([^<`]+)\s+<([^>]+)>`_{1,2}'

        def replace_explicit_ref(match):
            text = match.group(1).strip()
            target = match.group(2).strip()
            self.stats.cross_refs_converted += 1

            # Check if target is a URL
            if target.startswith('http://') or target.startswith('https://'):
                return f'[{text}]({target})'

            # Embedded-target reference marker: `<Target_>` points to a named
            # reference, so strip the trailing underscore before resolving.
            if target.endswith('_'):
                target = target[:-1].strip()

            # Check if target is in link targets
            target_lower = target.lower()
            if target_lower in self.link_targets:
                return f'[{text}]({self.link_targets[target_lower]})'

            # Otherwise treat as internal anchor
            slug = self._create_slug(target)
            return f'[{text}](#{slug})'

        content = re.sub(explicit_pattern, replace_explicit_ref, content)

        # Pattern for `text`_ style references (backticked). The opening-backtick
        # lookbehind (mirroring the anonymous twin in _resolve_anonymous_references)
        # stops the pattern starting at one code span's CLOSING backtick, swallowing
        # the prose between two spans, and eating the next span's leading underscore.
        backtick_pattern = r'(?<![`\w])`([^`]+)`_(?!_)'

        def replace_backtick_ref(match):
            text = match.group(1).strip()
            self.stats.cross_refs_converted += 1

            # Follow any indirect-target chain (`A`_ -> B -> section) so short
            # option labels resolve to the real section, not a dead same-page slug.
            target = self._resolve_indirect(text.lower())

            # Check if it's in link targets
            if target in self.link_targets:
                return f'[{text}]({self.link_targets[target]})'

            # Check if it's in anchor map
            if target in self.anchor_map:
                return f'[{text}](#{self.anchor_map[target]})'

            # Default to creating a slug from the resolved target name. Cross-page
            # anchor resolution (fix_cross_page_anchors.py) then points it at the
            # page that actually owns that section anchor.
            slug = self._create_slug(target)
            return f'[{text}](#{slug})'

        content = re.sub(backtick_pattern, replace_backtick_ref, content)

        # Anonymous references: `text`__ and word__
        # These link to anonymous targets (__URL) in document order.
        # We do a proper two-pass resolution here.
        content = self._resolve_anonymous_references(content)

        # Pattern for word_ style references (without backticks)
        # Match simple word references like Python_ or BuiltIn_
        # Don't match across lines, don't match dunder methods
        word_pattern = r'(?<![`\w_])(\w+)_(?![_\w`])'

        # Pre-compute regions that already form a Markdown link target so we
        # don't inject a nested link inside an existing URL (e.g. Wikipedia
        # `Shebang_(Unix)` URLs would otherwise become `[Shebang](#shebang)(Unix)`
        # — issue #8 follow-up).
        link_target_spans = [
            (m.start(), m.end())
            for m in re.finditer(r'\]\([^\s\)]*(?:\([^\)]*\))?[^\)]*\)', content)
        ]

        def _in_link_target(pos: int) -> bool:
            for s, e in link_target_spans:
                if s < pos < e:
                    return True
            return False

        def replace_word_ref(match):
            if _in_link_target(match.start()):
                return match.group(0)

            text = match.group(1).strip()

            # Skip if it looks like a Python dunder or internal name
            if text.startswith('_') or text.endswith('_'):
                return match.group(0)

            self.stats.cross_refs_converted += 1

            target = self._resolve_indirect(text.lower())

            if target in self.link_targets:
                return f'[{text}]({self.link_targets[target]})'

            if target in self.anchor_map:
                return f'[{text}](#{self.anchor_map[target]})'

            slug = self._create_slug(target)
            return f'[{text}](#{slug})'

        content = re.sub(word_pattern, replace_word_ref, content)

        # Restore the masked inline code spans verbatim. Nothing containing the
        # sentinel may leak to later pipeline stages.
        content = restore_code_spans(content, _masked_spans)

        return content

    def _resolve_indirect(self, name: str) -> str:
        """Follow an RST indirect-target chain to the final section/URL name.

        `.. _A: `B`_` makes A an alias for B; B may itself be an alias. Follow
        the chain (cycle-guarded) so `A`_ resolves to the terminal section's
        name, whose slug/anchor is then looked up or created.
        """
        cur = name.lower()
        seen = set()
        while cur in self.indirect_targets and cur not in seen:
            seen.add(cur)
            cur = self.indirect_targets[cur].strip().lower()
        return cur

    def _resolve_anonymous_references(self, content: str) -> str:
        """
        Resolve RST anonymous references (`text`__ and word__) with their targets.

        RST anonymous references are resolved in document order - the first
        reference matches the first target, etc.
        """
        # Find all anonymous reference positions.
        # Lookbehind on backtick_pattern ensures we start at an *opening* backtick
        # (not a closing one), preventing false matches like the closing ` of
        # `ROBOT_LIBRARY_VERSION` pairing with the opening ` of `__version__`.
        backtick_pattern = r'(?<![`\w])`([^`]+)`__'
        word_pattern = r'(?<![`\w])(\w+)__(?![_\w])'

        # Collect all reference positions with their matched text
        refs = []
        for m in re.finditer(backtick_pattern, content):
            refs.append((m.start(), m.end(), m.group(1), 'backtick'))
        for m in re.finditer(word_pattern, content):
            refs.append((m.start(), m.end(), m.group(1), 'word'))

        # Sort by position
        refs.sort(key=lambda x: x[0])

        # Get anonymous targets in order
        targets = getattr(self, 'anonymous_targets', [])

        # This resolver is invoked once per non-fenced chunk (via
        # _apply_outside_fences). Use a document-GLOBAL cursor so the i-th
        # anonymous reference of the whole file pairs with the i-th target —
        # rather than restarting at 0 in every chunk (which reused targets[0],
        # the previous root cause of mass mis-linking).
        base = getattr(self, 'anonymous_target_index', 0)

        # Build replacement content
        result = []
        last_end = 0

        for local_i, (start, end, text, ref_type) in enumerate(refs):
            gi = base + local_i
            # Add content before this reference
            result.append(content[last_end:start])

            # Get the target (URL or #anchor) by global position, else fall back
            if gi < len(targets):
                result.append(f'[{text}]({targets[gi]})')
            else:
                slug = self._create_slug(text)
                result.append(f'[{text}](#{slug})')

            self.stats.cross_refs_converted += 1
            last_end = end

        # Advance the global cursor for the next chunk / record final count.
        self.anonymous_target_index = base + len(refs)

        # Add remaining content
        result.append(content[last_end:])

        return ''.join(result)

    def convert_sections(self, content: str) -> str:
        """
        Convert RST section headers to Markdown headers.

        RST uses underlines (and optionally overlines) with =, -, ~, etc.
        """
        lines = content.split('\n')
        result = []
        i = 0
        in_fence = False
        fence_char = ''
        fence_len = 0

        while i < len(lines):
            line = lines[i]
            stripped = line.lstrip()
            fence_match = re.match(r'^(`{3,}|~{3,})', stripped)
            if fence_match:
                token = fence_match.group(1)
                prev_line = lines[i - 1] if i > 0 else ''
                if not in_fence:
                    if i == 0 or prev_line.strip() == '':
                        in_fence = True
                        fence_char = token[0]
                        fence_len = len(token)
                        result.append(line)
                        i += 1
                        continue
                elif token[0] == fence_char and len(token) >= fence_len and stripped[len(token):].strip() == '':
                    in_fence = False
                    fence_char = ''
                    fence_len = 0
                    result.append(line)
                    i += 1
                    continue

            if in_fence:
                result.append(line)
                i += 1
                continue

            # Check for overline + title + underline pattern
            if i + 2 < len(lines):
                next_line = lines[i + 1]
                after_line = lines[i + 2]

                # Overlined header: === / Title / ===
                if (self._is_section_line(line) and
                    next_line.strip() and
                    self._is_section_line(after_line) and
                    line[0] == after_line[0] and
                    len(line.rstrip()) >= len(next_line.strip())):

                    char = line[0]
                    level = self._get_section_level(char)
                    title = next_line.strip()
                    result.append(f'{"#" * level} {title}')
                    result.append('')
                    i += 3
                    continue

            # Check for title + underline pattern
            if i + 1 < len(lines):
                next_line = lines[i + 1]

                if (line.strip() and
                    not line.startswith(' ') and
                    not line.startswith('.') and
                    not line.startswith('|') and
                    self._is_section_line(next_line) and
                    len(next_line.rstrip()) >= len(line.rstrip())):

                    char = next_line[0]
                    level = self._get_section_level(char)
                    title = line.strip()
                    result.append(f'{"#" * level} {title}')
                    result.append('')
                    i += 2
                    continue

            result.append(line)
            i += 1

        return '\n'.join(result)

    def convert_tables(self, content: str) -> str:
        """
        Convert RST tables to Markdown tables.

        Handles grid tables with ``+---+`` borders and simple tables with
        ``=====`` separators. Also recognises ``.. table::`` directives that
        precede either form. All conversions skip regions inside fenced code
        blocks via :py:meth:`_apply_outside_fences`.
        """
        def transform(text: str) -> str:
            lines = text.split('\n')
            result: List[str] = []
            i = 0
            simple_sep = re.compile(r'^\s*=+(\s+=+)+\s*$')
            table_directive = re.compile(r'^\s*\.\.[ \t]+table::[ \t]*[^\n]*$')

            while i < len(lines):
                line = lines[i]
                stripped = line.lstrip()

                if table_directive.match(line):
                    skip = i + 1
                    while skip < len(lines) and re.match(r'^[ \t]+:[^:\n]+:[^\n]*$', lines[skip]):
                        skip += 1
                    while skip < len(lines) and lines[skip].strip() == '':
                        skip += 1
                    if skip < len(lines) and simple_sep.match(lines[skip]):
                        md_table, end = self._convert_simple_table(lines, skip)
                        if md_table is not None:
                            result.append(md_table)
                            i = end
                            continue
                    if skip < len(lines):
                        next_stripped = lines[skip].lstrip()
                        if next_stripped.startswith('+') and re.match(r'^\+[-=+]+\+$', next_stripped):
                            table_lines, table_end = self._extract_grid_table(lines, skip)
                            if table_lines:
                                result.append(self._parse_grid_table_v2(table_lines))
                                i = table_end
                                continue

                if stripped.startswith('+') and re.match(r'^\+[-=+]+\+$', stripped):
                    table_lines, table_end = self._extract_grid_table(lines, i)
                    if table_lines:
                        md_table = self._parse_grid_table_v2(table_lines)
                        result.append(md_table)
                        i = table_end
                        continue

                if simple_sep.match(line):
                    md_table, end = self._convert_simple_table(lines, i)
                    if md_table is not None:
                        result.append(md_table)
                        i = end
                        continue

                result.append(line)
                i += 1

            return '\n'.join(result)

        return self._apply_outside_fences(content, transform)

    def _extract_grid_table(self, lines: List[str], start: int) -> Tuple[List[str], int]:
        """Extract a complete grid table from lines starting at given index."""
        table_lines = []
        i = start

        # Get the indentation of the first line
        first_line = lines[i]
        indent = len(first_line) - len(first_line.lstrip())
        first_border = first_line.lstrip()

        # Count the number of columns from the first border
        expected_cols = first_border.count('+') - 1

        table_lines.append(first_border)
        i += 1
        found_header_sep = False
        found_final_border = False

        while i < len(lines):
            line = lines[i]

            # Check if line is empty
            if not line.strip():
                # Empty line - if we've seen content and a border, table is done
                if len(table_lines) > 1 and table_lines[-1].startswith('+'):
                    found_final_border = True
                    break
                i += 1
                continue

            line_stripped = line.lstrip()
            line_indent = len(line) - len(line_stripped)

            # Table lines should be at the same indentation
            if line_indent != indent:
                break

            # Table lines must start with + or |
            if not (line_stripped.startswith('+') or line_stripped.startswith('|')):
                break

            table_lines.append(line_stripped)

            # Track if we've seen the header separator (with =)
            if line_stripped.startswith('+') and '=' in line_stripped:
                found_header_sep = True

            i += 1

        # Verify we have a valid table (at least header + separator + one row + footer)
        if len(table_lines) >= 4 and table_lines[0].startswith('+') and table_lines[-1].startswith('+'):
            self.stats.tables_converted += 1
            return table_lines, i

        # Didn't find a valid table
        return [], start

    def _render_rich_cell(self, tokens: list) -> str:
        """Render a cell's token list to an HTML-enriched string.

        Tokens are (type, content) tuples where type is 'text', 'blank', or
        'bullet'.  Plain-text-only cells are returned unchanged (no HTML added).
        """
        if not tokens:
            return ''

        # Fast path: no structure tokens — all plain text
        if all(t == 'text' for t, _ in tokens):
            return ' '.join(c for _, c in tokens)

        # Split into segments at blank boundaries
        segments: list = []
        current: list = []
        for t, c in tokens:
            if t == 'blank':
                if current:
                    segments.append(current)
                    current = []
            else:
                current.append((t, c))
        if current:
            segments.append(current)

        rendered = []
        for seg in segments:
            bullets = [(t, c) for t, c in seg if t == 'bullet']
            texts = [(t, c) for t, c in seg if t == 'text']

            if bullets and not texts:
                # Pure bullet list
                lis = ''.join(f'<li>{c}</li>' for _, c in bullets)
                rendered.append(f'<ul>{lis}</ul>')
            elif texts and not bullets:
                # Pure text paragraph
                rendered.append(' '.join(c for _, c in texts))
            else:
                # Mixed (e.g. "Shared attributes:" heading then bullets):
                # preserve token order, flush bullet runs as <ul>
                parts: list = []
                pending_bullets: list = []
                for t, c in seg:
                    if t == 'bullet':
                        pending_bullets.append(c)
                    else:
                        if pending_bullets:
                            lis = ''.join(f'<li>{b}</li>' for b in pending_bullets)
                            parts.append(f'<ul>{lis}</ul>')
                            pending_bullets = []
                        parts.append(c)
                if pending_bullets:
                    lis = ''.join(f'<li>{b}</li>' for b in pending_bullets)
                    parts.append(f'<ul>{lis}</ul>')
                rendered.append('<br>'.join(parts))

        return '<br>'.join(rendered)

    def _parse_grid_table_v2(self, table_lines: List[str]) -> str:
        """Parse RST grid table lines and convert to Markdown."""
        if not table_lines:
            return ''

        # Find column positions from the first border line
        first_border = table_lines[0]
        col_positions = []
        for i, char in enumerate(first_border):
            if char == '+':
                col_positions.append(i)

        if len(col_positions) < 2:
            return '\n'.join(table_lines)  # Not a valid table

        # Extract cell contents as token lists.
        # Each token is (type, content) where type is 'text', 'blank', or 'bullet'.
        rows = []
        current_row = [[] for _ in range(len(col_positions) - 1)]
        header_row_idx = -1

        for line in table_lines:
            if line.startswith('+'):
                # This is a separator line
                if current_row and any(len(cell) > 0 for cell in current_row):
                    rows.append(current_row)
                    current_row = [[] for _ in range(len(col_positions) - 1)]

                # Check if it's a header separator (uses =)
                if '=' in line and rows:
                    header_row_idx = len(rows) - 1
            elif line.startswith('|'):
                # This is a content line - extract cells by position
                for col_idx in range(len(col_positions) - 1):
                    start = col_positions[col_idx] + 1
                    end = col_positions[col_idx + 1]
                    if end <= len(line):
                        cell_content = line[start:end].strip()
                        # Remove the trailing |
                        if cell_content.endswith('|'):
                            cell_content = cell_content[:-1].strip()

                        # Handle RST line-block markers (`| ` at start of a cell
                        # line). These force a line break — each `| ` line is a
                        # separate line rendered with <br>, not merged.
                        is_lineblock = False
                        if cell_content.startswith('| '):
                            cell_content = cell_content[2:].strip()
                            is_lineblock = True
                        elif cell_content.startswith('|'):
                            cell_content = cell_content[1:].strip()
                            is_lineblock = True

                        tokens = current_row[col_idx]
                        if not cell_content:
                            # Blank intra-cell line → paragraph break marker
                            if tokens:
                                tokens.append(('blank', ''))
                        elif cell_content.startswith('* '):
                            # RST bullet list item
                            tokens.append(('bullet', cell_content[2:].strip()))
                        elif is_lineblock:
                            # RST line-block line — its own line (<br>-separated)
                            tokens.append(('lineblock', cell_content))
                        else:
                            # Regular text or continuation of previous token
                            if tokens and tokens[-1][0] in ('text', 'bullet', 'lineblock'):
                                t, prev = tokens[-1]
                                tokens[-1] = (t, prev + ' ' + cell_content)
                            else:
                                tokens.append(('text', cell_content))

        if not rows:
            return '\n'.join(table_lines)

        # Build markdown table
        md_lines = []
        num_cols = len(col_positions) - 1

        for idx, row in enumerate(rows):
            rendered = [self._render_rich_cell(cell_tokens) for cell_tokens in row]
            md_lines.append('| ' + ' | '.join(rendered) + ' |')

            # Add separator after header row
            if idx == header_row_idx or (header_row_idx == -1 and idx == 0):
                md_lines.append('| ' + ' | '.join(['---'] * num_cols) + ' |')

        return '\n'.join(md_lines)

    def convert_figures(self, content: str) -> str:
        """
        Convert RST figures to Markdown images.

        RST:
            .. figure:: path/to/image.png

               Caption text

        MD:
            ![Caption text](path/to/image.png)
        """
        # Figure with an optional caption. The caption is an INDENTED block that
        # follows the directive/options; a following column-0 paragraph is NOT
        # the caption. The old pattern captured the next line unconditionally, so
        # a caption-less figure (image + :width: only) swallowed the following
        # paragraph as its caption (seen on the libdoc page).
        pattern = re.compile(
            r'^[ \t]*\.\.[ \t]+figure::[ \t]*([^\n]+)\n'
            r'((?:[ \t]+:[^\n]*\n)*)'                       # options (:width: etc.)
            r'((?:[ \t]*\n)?(?:[ \t]+[^\n]+\n?)*)',         # indented caption block
            re.MULTILINE,
        )

        def replace_figure(match):
            path = match.group(1).strip()
            caption_block = match.group(3) or ''
            caption = ' '.join(ln.strip() for ln in caption_block.split('\n') if ln.strip())
            self.stats.figures_converted += 1

            # Adjust path if needed (remove src/ prefix if present for MkDocs)
            if path.startswith('src/'):
                path = '../assets/images/' + path[4:]

            alt_text = caption if caption else 'Figure'

            if caption:
                return f'![{alt_text}]({path})\n\n*{caption}*\n\n'
            else:
                return f'![{alt_text}]({path})\n\n'

        content = pattern.sub(replace_figure, content)

        # Simple image directive
        img_pattern = r'\.\.\s+image::\s*([^\n]+)'
        content = re.sub(img_pattern, r'![](\1)', content)

        return content

    def convert_lists(self, content: str) -> str:
        """
        Convert RST lists to Markdown lists.

        RST uses various bullet characters and #. for numbered lists.
        """
        # Numbered list with #.
        content = re.sub(r'^#\.\s+', '1. ', content, flags=re.MULTILINE)

        content = self._reindent_ordered_continuations(content)

        return content

    def _reindent_ordered_continuations(self, content: str) -> str:
        """Re-indent enumerated-list continuation blocks to 4 spaces.

        RST indents an enumerated-list item's continuation content to align with
        the text after the marker — 3 columns for a single-digit ``N. `` marker.
        Python-Markdown (tab_length 4) needs 4-space indentation for a
        blank-line-separated continuation paragraph to stay inside the ``<li>``;
        at 3 spaces the paragraph terminates the list and the next ``N.`` opens a
        fresh ``<ol>`` restarting at 1. Bump each continuation line by ``4 -
        marker_width`` (i.e. +1 for single-digit markers; a no-op for ``10. ``
        which is already 4-wide).

        Conservative and scoped: only column-0 ordered markers are handled;
        lines inside fenced code blocks are left untouched (nested code in a list
        item is a separate concern); an item ends at the first non-blank line
        indented less than the marker width.
        """
        lines = content.split('\n')
        out: List[str] = []
        marker_re = re.compile(r'^(\d+\.[ \t]+)\S')
        fence_re = re.compile(r'^[ \t]*(`{3,}|~{3,})')
        in_fence = False
        marker_width = 0   # >0 while inside an ordered-list item's continuation
        shift = 0
        for line in lines:
            fm = fence_re.match(line)
            if fm:
                in_fence = not in_fence
                out.append(line)             # fenced blocks left as-is
                continue
            if in_fence:
                out.append(line)
                continue

            mm = marker_re.match(line)
            if mm:
                marker_width = len(mm.group(1))
                shift = max(0, 4 - marker_width)
                out.append(line)
                continue

            if marker_width:
                stripped = line.strip()
                if stripped == '':
                    out.append(line)          # blank line — item may continue
                    continue
                indent = len(line) - len(line.lstrip(' '))
                if indent >= marker_width:
                    out.append(' ' * shift + line if shift else line)
                    continue
                # non-blank line indented less than the marker → item ended
                marker_width = 0
                shift = 0
            out.append(line)

        return '\n'.join(out)

    def _process_includes(self, content: str, rst_path: Path) -> str:
        """Inline ``.. include:: <file>`` directives, resolving the path relative
        to the including RST file.

        With the ``:literal:`` option the file is emitted as a fenced ``text``
        block (the copyright notice uses this). Without it, the raw file content
        is inlined. A missing/unresolvable file falls back to the previous
        behaviour (the directive is dropped).
        """
        pattern = re.compile(
            r'^[ \t]*\.\.[ \t]+include::[ \t]+(?P<target>\S+)[ \t]*\n'
            r'(?P<options>(?:[ \t]+:[^\n]*\n)*)',
            re.MULTILINE,
        )

        def repl(match):
            target = match.group('target')
            options = match.group('options') or ''
            try:
                path = (rst_path.parent / target).resolve()
                text = path.read_text(encoding='utf-8', errors='replace').rstrip('\n')
            except (OSError, ValueError):
                return ''  # unresolved include — drop (previous behaviour)
            if ':literal:' in options:
                fence = self._block_fence(text)
                return f'{fence}text\n{text}\n{fence}\n'
            return text + '\n'

        return pattern.sub(repl, content)

    def remove_rst_directives(self, content: str) -> str:
        """Remove or convert remaining RST directives."""
        # Remove anonymous reference targets: __ URL or __ `text`_
        content = re.sub(r'^__\s+https?://[^\s]+\s*$', '', content, flags=re.MULTILINE)
        content = re.sub(r'^__\s+`[^`]+`_\s*$', '', content, flags=re.MULTILINE)
        content = re.sub(r'^__\s+\[[^\]]+\]\([^)]+\)\s*$', '', content, flags=re.MULTILINE)

        # Remove table of contents directive
        content = re.sub(r'\.\.\s+contents::.*?(?=\n\n|\n[^\s]|\Z)', '', content, flags=re.DOTALL)

        # Remove sectnum directive
        content = re.sub(r'\.\.\s+sectnum::.*?(?=\n\n|\n[^\s]|\Z)', '', content, flags=re.DOTALL)

        # Remove include directives (we handle file inclusion separately)
        content = re.sub(r'\.\.\s+include::.*\n', '', content)

        # Remove default-role directive
        content = re.sub(r'\.\.\s+default-role::.*\n', '', content)

        # Remove role definitions
        content = re.sub(r'\.\.\s+role::.*\n', '', content)

        # Remove footer directive
        content = re.sub(r'\.\.\s+footer::.*\n', '', content)

        # Remove class directive from tables
        content = re.sub(r'\s+:class:\s+\w+', '', content)

        # Remove raw directives
        content = re.sub(r'\.\.\s+raw::.*?(?=\n\n|\n[^\s]|\Z)', '', content, flags=re.DOTALL)

        # Remove table directives (just the directive, keep content)
        content = re.sub(r'\.\.\s+table::[^\n]*\n', '', content)

        return content

    def convert_substitutions(self, content: str) -> str:
        """Convert RST substitution references."""
        # |version| -> will be handled by MkDocs variables
        content = re.sub(r'\|version\|', '{{ version }}', content)
        content = re.sub(r'\|copy\|', '(C)', content)

        return content

    def _apply_outside_fences(self, content: str, transform, robust: bool = False) -> str:
        """
        Apply ``transform(text)`` only to regions outside fenced code blocks.

        Recognises GFM fences using three or more backticks or tildes. By default
        a line is only treated as an opening fence when the previous line is blank
        or absent — this prevents RST section underlines (``~~~~`` directly under
        a title) from being misread as fence openers (needed for passes that run
        before section conversion, e.g. convert_postfix_roles).

        With ``robust=True`` the blank-before-opening guard is dropped and pure
        CommonMark fence tracking is used (any ``` when not already in a fence
        opens one). Safe — and more accurate — for passes that run AFTER
        convert_sections (RST underlines are gone), e.g. convert_cross_references.
        This avoids mis-tracking around nested ```` ```markdown ```` example
        blocks, which previously left anonymous references (and their global
        pairing cursor) stranded inside a phantom fence.
        """
        lines = content.split('\n')
        chunks: List[str] = []
        buffer: List[str] = []
        in_fence = False
        fence_char = ''
        fence_len = 0
        prev_line = ''
        first_line = True

        def flush_buffer():
            if buffer:
                chunks.append(transform('\n'.join(buffer)))
                buffer.clear()

        # Tracks whether the previous emitted line was a fence delimiter so we
        # can recognise back-to-back fences (a closer immediately followed by
        # a new opener with no blank line in between).
        prev_was_fence_delim = False
        for line in lines:
            stripped = line.lstrip()
            fence_match = re.match(r'^(`{3,}|~{3,})', stripped)
            if fence_match:
                token = fence_match.group(1)
                if not in_fence:
                    if robust or first_line or prev_line.strip() == '' or prev_was_fence_delim:
                        flush_buffer()
                        chunks.append(line)
                        in_fence = True
                        fence_char = token[0]
                        fence_len = len(token)
                        prev_line = line
                        first_line = False
                        prev_was_fence_delim = True
                        continue
                elif token[0] == fence_char and len(token) >= fence_len and stripped[len(token):].strip() == '':
                    chunks.append(line)
                    in_fence = False
                    fence_char = ''
                    fence_len = 0
                    prev_line = line
                    first_line = False
                    prev_was_fence_delim = True
                    continue
            if in_fence:
                chunks.append(line)
            else:
                buffer.append(line)
            prev_line = line
            first_line = False
            prev_was_fence_delim = False

        flush_buffer()
        return '\n'.join(chunks)

    def convert_literal_blocks(self, content: str) -> str:
        """
        Convert RST literal-block markers (``paragraph::`` and bare ``::``)
        followed by an indented block into fenced code blocks.

        RST rule for the trailing ``::``:
        - ``::`` alone on a line is dropped entirely.
        - ``::`` preceded by whitespace drops both colons and the whitespace.
        - ``::`` attached directly to text becomes a single ``:``.

        The following block is recognised when every non-blank line is indented
        by at least two spaces consistently. The shared indent is removed and
        the body is wrapped in a triple-backtick fence. Skipped inside existing
        fenced code blocks so the pass is idempotent.
        """
        def transform(text: str) -> str:
            blocks = self._split_blocks(text)
            i = 0
            output: List[str] = []
            while i < len(blocks):
                kind, block_text, trailing = blocks[i]
                if kind == 'blank':
                    output.append(block_text + trailing)
                    i += 1
                    continue

                rewritten, has_marker = self._strip_literal_marker(block_text)
                if (has_marker and i + 2 < len(blocks)
                        and blocks[i + 1][0] == 'blank'
                        and blocks[i + 2][0] == 'text'
                        and self._dedent_block(blocks[i + 2][1]) is not None):
                    blank_kind, blank_text, blank_trailing = blocks[i + 1]
                    # Collect the FULL literal block: consecutive indented text
                    # blocks AND the blank lines between them. An internal blank
                    # line must NOT truncate the block — the old code fenced only
                    # blocks[i+2] and left the remaining indented lines as stray
                    # prose (and, being still-indented, they rendered as a second
                    # code block or leaked a fake heading). Stop at the first
                    # dedented (column-0) text block.
                    segs = []
                    j = i + 2
                    while j < len(blocks):
                        bk, bt, btr = blocks[j]
                        if bk == 'text':
                            if self._dedent_block(bt) is None:
                                break
                            segs.append((bt, btr))
                            j += 1
                        elif (j + 1 < len(blocks) and blocks[j + 1][0] == 'text'
                              and self._dedent_block(blocks[j + 1][1]) is not None):
                            segs.append((bt, btr))   # internal blank — keep
                            j += 1
                        else:
                            break
                    combined = ''.join(t + tr for t, tr in segs).rstrip('\n')
                    dedented = self._dedent_block(combined)
                    if dedented is not None:
                        body, language = dedented
                        if rewritten.strip():
                            output.append(rewritten + trailing)
                            output.append(blank_text + blank_trailing)
                        fence = self._block_fence(body)
                        # A bare `::` literal block holds plain output/text
                        # (tracebacks, `*INFO*` logs), not code. Emit an explicit
                        # `text` language so mkdocs.yml's `default_lang: python`
                        # does not colorize it. Explicit `.. sourcecode:: X`
                        # blocks (which carry a language) are unaffected.
                        fence_open = f'{fence}{language}' if language else f'{fence}text'
                        output.append(f'{fence_open}\n{body}\n{fence}')
                        output.append(blocks[j - 1][2])
                        self.stats.literal_blocks_converted += 1
                        i = j
                        continue

                if has_marker:
                    output.append(rewritten + trailing)
                else:
                    output.append(block_text + trailing)
                i += 1

            return ''.join(output)

        return self._apply_outside_fences(content, transform)

    def _split_blocks(self, text: str) -> List[Tuple[str, str, str]]:
        """
        Split text into blocks separated by blank lines.

        Each tuple is ``(kind, body, trailing)`` where ``kind`` is ``'text'`` or
        ``'blank'``, ``body`` is the content of the block (without trailing
        newlines) and ``trailing`` is the run of newline characters that
        terminated the block. Concatenating ``body + trailing`` over all blocks
        reconstructs the input verbatim.
        """
        blocks: List[Tuple[str, str, str]] = []
        lines = text.split('\n')
        i = 0
        n = len(lines)
        last_index = n - 1
        while i < n:
            if lines[i].strip() == '':
                start = i
                while i < n and lines[i].strip() == '':
                    i += 1
                blank_count = i - start
                if i == n and start == last_index:
                    blocks.append(('blank', '', ''))
                else:
                    blocks.append(('blank', '', '\n' * blank_count))
            else:
                start = i
                while i < n and lines[i].strip() != '':
                    i += 1
                body = '\n'.join(lines[start:i])
                trailing = '\n' if i < n else ''
                blocks.append(('text', body, trailing))
        return blocks

    def _strip_literal_marker(self, block_text: str) -> Tuple[str, bool]:
        """
        Strip a trailing ``::`` literal-block marker from a paragraph block.

        Returns the rewritten block and a flag indicating whether a marker was
        present. The block_text passed in MUST be a non-blank text block.
        """
        lines = block_text.split('\n')
        last = lines[-1].rstrip()
        if not last.endswith('::'):
            return block_text, False

        if last.strip() == '::':
            lines = lines[:-1]
            return '\n'.join(lines), True

        prefix = last[:-2]
        if prefix and prefix[-1].isspace():
            prefix = prefix.rstrip()
        else:
            prefix = prefix + ':'
        lines[-1] = prefix
        return '\n'.join(lines), True

    def _dedent_block(self, block_text: str) -> Optional[Tuple[str, str]]:
        """
        Return ``(dedented_body, language)`` if every non-blank line of
        ``block_text`` is indented by two or more spaces. Otherwise ``None``.

        The smallest common leading-space count is removed. If the first
        non-blank line begins with a shell prompt (``$``) the inferred language
        is ``bash``; otherwise the language is empty.
        """
        lines = block_text.split('\n')
        indents: List[int] = []
        for line in lines:
            if line.strip() == '':
                continue
            stripped = line.lstrip(' ')
            indent = len(line) - len(stripped)
            if indent < 2 or line[:indent] != ' ' * indent:
                return None
            indents.append(indent)

        if not indents:
            return None

        min_indent = min(indents)
        body_lines = [line[min_indent:] if len(line) >= min_indent else line.lstrip(' ')
                      for line in lines]
        while body_lines and body_lines[-1].strip() == '':
            body_lines.pop()

        first_non_blank = next((ln for ln in body_lines if ln.strip()), '')
        language = ''
        if first_non_blank.lstrip().startswith('$'):
            language = 'bash'

        return '\n'.join(body_lines), language

    def convert_raw_html(self, content: str) -> str:
        """
        Dedent ``.. raw:: html`` blocks so MkDocs renders the inline HTML.

        RST indents the body by at least one space; an indented block of HTML
        is rendered as ``<pre>`` by CommonMark. Stripping the leading common
        indent lets ``md_in_html`` / ``pymdownx`` extensions interpret the HTML
        natively.
        """
        pattern = re.compile(
            r'^(?P<indent>[ \t]*)\.\.[ \t]+raw::[ \t]+html[ \t]*\n'
            r'(?P<options>(?:[ \t]*:[^\n]*\n)*)'
            r'[ \t]*\n'
            r'(?P<body>(?:[ \t]+[^\n]*\n?|[ \t]*\n)+)',
            re.MULTILINE,
        )

        def replace(match):
            body = match.group('body')
            body_lines = body.split('\n')
            non_blank = [ln for ln in body_lines if ln.strip()]
            if not non_blank:
                return ''
            min_indent = min(len(ln) - len(ln.lstrip(' \t')) for ln in non_blank)
            dedented = []
            for line in body_lines:
                if line.strip() == '':
                    dedented.append('')
                elif len(line) >= min_indent:
                    dedented.append(line[min_indent:])
                else:
                    dedented.append(line.lstrip(' \t'))
            while dedented and dedented[-1].strip() == '':
                dedented.pop()
            self.stats.raw_html_blocks_dedented += 1
            return '\n'.join(dedented) + '\n'

        return pattern.sub(replace, content)

    def _convert_simple_table(self, lines: List[str], start: int) -> Tuple[Optional[str], int]:
        """
        Try to parse an RST simple table starting at ``lines[start]``.

        On success returns ``(markdown_table, end_index)`` where ``end_index``
        is the index of the line *after* the closing separator. On failure
        returns ``(None, start)`` so the caller can leave the line untouched.
        """
        sep_re = re.compile(r'^(\s*)=+(\s+=+)+\s*$')
        top = lines[start]
        top_match = sep_re.match(top)
        if not top_match:
            return None, start
        indent = top_match.group(1)

        col_ranges: List[Tuple[int, int]] = []
        in_col = False
        col_start = 0
        for idx, ch in enumerate(top):
            if ch == '=' and not in_col:
                in_col = True
                col_start = idx
            elif ch != '=' and in_col:
                col_ranges.append((col_start, idx))
                in_col = False
        if in_col:
            col_ranges.append((col_start, len(top)))

        if len(col_ranges) < 2:
            return None, start

        i = start + 1
        n = len(lines)
        header_rows: List[List[str]] = []
        while i < n:
            line = lines[i]
            if sep_re.match(line) and line.startswith(indent):
                break
            if line.strip() == '':
                i += 1
                continue
            if not line.startswith(indent):
                return None, start
            header_rows.append(self._slice_columns(line, col_ranges))
            i += 1
        else:
            return None, start

        if not header_rows:
            return None, start

        i += 1
        body_rows: List[List[str]] = []
        current: List[List[str]] = []
        while i < n:
            line = lines[i]
            if sep_re.match(line) and line.startswith(indent):
                if current:
                    body_rows.append(self._merge_row(current))
                    current = []
                i += 1
                end = i
                break
            if line.strip() == '':
                if current:
                    body_rows.append(self._merge_row(current))
                    current = []
                i += 1
                continue
            if not line.startswith(indent):
                return None, start
            row = self._slice_columns(line, col_ranges)
            # In RST simple tables a new row begins whenever the first column
            # has content; lines whose first column is empty are continuation
            # lines belonging to the previous row.
            if row and row[0].strip() and current:
                body_rows.append(self._merge_row(current))
                current = []
            current.append(row)
            i += 1
        else:
            return None, start

        header = self._merge_row(header_rows)
        md_lines = []
        md_lines.append(indent + '| ' + ' | '.join(header) + ' |')
        md_lines.append(indent + '| ' + ' | '.join(['---'] * len(header)) + ' |')
        for row in body_rows:
            row = (row + [''] * len(header))[:len(header)]
            md_lines.append(indent + '| ' + ' | '.join(row) + ' |')

        self.stats.simple_tables_converted += 1
        self.stats.tables_converted += 1
        return '\n'.join(md_lines), end

    def _slice_columns(self, line: str, col_ranges: List[Tuple[int, int]]) -> List[str]:
        """Slice ``line`` by the given column ranges, padding short lines."""
        cells = []
        for idx, (start, end) in enumerate(col_ranges):
            if idx == len(col_ranges) - 1:
                cell = line[start:] if start < len(line) else ''
            else:
                cell = line[start:end] if start < len(line) else ''
            cells.append(cell.strip())
        return cells

    def _merge_row(self, rows: List[List[str]]) -> List[str]:
        """Merge multi-line simple-table cells with single-space joins."""
        if not rows:
            return []
        width = len(rows[0])
        merged = ['' for _ in range(width)]
        for row in rows:
            for idx in range(width):
                cell = row[idx] if idx < len(row) else ''
                if not cell:
                    continue
                if merged[idx]:
                    merged[idx] += ' ' + cell
                else:
                    merged[idx] = cell
        return merged

    def _is_section_line(self, line: str) -> bool:
        """Check if line is a section underline/overline."""
        line = line.rstrip()
        if not line or len(line) < 3:
            return False
        char = line[0]
        return char in self.SECTION_CHARS and all(c == char for c in line)

    def _get_section_level(self, char: str) -> int:
        """Get Markdown header level from RST section character."""
        # Track order of section characters as they appear
        if char not in self.section_chars_seen:
            self.section_chars_seen.append(char)
        return self.section_chars_seen.index(char) + 1

    def _create_slug(self, text: str) -> str:
        """Create a URL-friendly slug from text."""
        # Convert to lowercase
        slug = text.lower()
        # Replace spaces and underscores with hyphens
        slug = re.sub(r'[\s_]+', '-', slug)
        # Remove non-alphanumeric characters except hyphens
        slug = re.sub(r'[^a-z0-9-]', '', slug)
        # Remove multiple consecutive hyphens
        slug = re.sub(r'-+', '-', slug)
        # Remove leading/trailing hyphens
        slug = slug.strip('-')
        return slug

    # RST option-list entry: optional indent, one or more comma-separated
    # option tokens (-x / --xxx), an optional <arg>, then either 2+ spaces and
    # a same-line description, or end-of-line (description on following lines).
    _OPTION_RE = re.compile(
        r'^(?P<indent>\s+)'
        r'(?P<spec>-{1,2}[A-Za-z][\w-]*'
        r'(?:,\s*-{1,2}[A-Za-z][\w-]*)*'
        r'(?:\s+<[^>]+>)?)'
        r'(?:(?P<gap>\s{2,})(?P<desc>\S.*))?$'
    )
    _OPTION_FENCE_RE = re.compile(r'^(`{3,}|~{3,})(.*)$')

    def convert_option_lists(self, content: str) -> str:
        """
        Convert RST option-list blocks to MkDocs ``def_list`` definitions.

        Each option entry becomes a term (the option spec, as inline code) and
        a definition (its description). Both the same-line style (description on
        the option line) and the next-line style (description on following
        indented lines, as in Libdoc) are supported; multi-line descriptions are
        joined. Runs after code/literal blocks are fenced so that command-line
        examples inside code blocks are never treated as option lists. A block
        must have at least two entries to be converted.
        """
        lines = content.split('\n')
        result: List[str] = []
        i = 0
        in_fence = False
        fence_char = ''
        fence_len = 0

        while i < len(lines):
            line = lines[i]

            # Track fenced code blocks (robust CommonMark closer rule) and never
            # convert option-like lines inside them.
            fm = self._OPTION_FENCE_RE.match(line.lstrip())
            if fm:
                marker, rest = fm.group(1), fm.group(2)
                if not in_fence:
                    in_fence = True
                    fence_char = marker[0]
                    fence_len = len(marker)
                elif (marker[0] == fence_char and len(marker) >= fence_len
                      and rest.strip() == ''):
                    in_fence = False
                result.append(line)
                i += 1
                continue
            if in_fence:
                result.append(line)
                i += 1
                continue

            m = self._OPTION_RE.match(line)
            if m:
                option_indent = len(m.group('indent'))
                entries: List[Tuple[str, List[str]]] = []
                j = i
                while j < len(lines):
                    lj = lines[j]
                    if self._OPTION_FENCE_RE.match(lj.lstrip()):
                        break
                    if lj.strip() == '':
                        break
                    mj = self._OPTION_RE.match(lj)
                    indent_j = len(lj) - len(lj.lstrip())
                    if mj and indent_j == option_indent:
                        desc_parts: List[str] = []
                        if mj.group('desc'):
                            desc_parts.append(mj.group('desc').strip())
                        entries.append((mj.group('spec'), desc_parts))
                        j += 1
                    elif indent_j > option_indent and entries:
                        entries[-1][1].append(lj.strip())
                        j += 1
                    else:
                        break

                if len(entries) >= 2:
                    if result and result[-1].strip() != '':
                        result.append('')
                    # Blank line between entries: without it, def_list lazily
                    # absorbs the next term into the previous definition and
                    # produces nested <dl> elements.
                    for idx, (spec, desc_parts) in enumerate(entries):
                        if idx > 0:
                            result.append('')
                        desc = ' '.join(p for p in desc_parts if p)
                        # Emit the option as a role placeholder so the term is
                        # classed .option by render_roles.py (kept out of the
                        # downstream passes, like every other role).
                        result.append(self._role_placeholder('option', spec))
                        result.append(f':   {desc}' if desc else ':')
                    result.append('')
                    i = j
                    continue

            result.append(line)
            i += 1

        return '\n'.join(result)

    def convert_file(self, rst_path: Path, md_path: Optional[Path] = None) -> str:
        """
        Convert a single RST file to Markdown.

        Args:
            rst_path: Path to RST file
            md_path: Optional path for output (defaults to target dir)

        Returns:
            Converted Markdown content
        """
        self.reset_file_state()
        content = rst_path.read_text(encoding='utf-8')

        # Inline `.. include:: <file>` directives before anything strips them.
        # remove_rst_directives used to delete the directive line and silently
        # drop the included content (e.g. the entire copyright notice, included
        # via `.. include:: COPYRIGHT.txt` with the `:literal:` option).
        content = self._process_includes(content, rst_path)

        # Apply conversions in order
        content = self.extract_link_targets(content)
        content = self.convert_postfix_roles(content)
        content = self.convert_custom_roles(content)
        content = self.convert_inline_code(content)
        content = self.convert_code_blocks(content)
        content = self.convert_literal_blocks(content)
        content = self.convert_admonitions(content)
        content = self.convert_sections(content)
        # After convert_sections so RST section underlines (~~~~, ````) are gone
        # and won't be mistaken for tilde/backtick code fences; before
        # convert_cross_references so links inside descriptions still resolve.
        content = self.convert_option_lists(content)
        content = self.convert_figures(content)
        content = self.convert_raw_html(content)
        content = self.convert_tables(content)
        content = self.convert_cross_references(content)
        content = self.convert_substitutions(content)
        content = self.remove_rst_directives(content)
        content = self.convert_lists(content)

        # Clean up multiple blank lines
        content = re.sub(r'\n{3,}', '\n\n', content)

        # Prevention: anonymous references and targets must be 1:1 per RST file.
        # A mismatch means the positional pairing has drifted (the defect that
        # produced the mass mis-linking). Record it so it can never silently
        # regress — surfaced in the conversion summary.
        n_refs = getattr(self, 'anonymous_target_index', 0)
        n_targets = len(getattr(self, 'anonymous_targets', []))
        if n_refs != n_targets:
            self.stats.warnings.append(
                f"{rst_path.name}: anonymous refs ({n_refs}) != targets "
                f"({n_targets}) — positional pairing may be off"
            )

        self.stats.files_processed += 1

        return content

    def convert_all(self, dry_run: bool = False) -> ConversionStats:
        """
        Convert all RST files in the source directory.

        Args:
            dry_run: If True, don't write files, just process

        Returns:
            Conversion statistics
        """
        # Ensure target directory exists
        if not dry_run:
            self.target_dir.mkdir(parents=True, exist_ok=True)

        # Find all RST files
        rst_files = list(self.source_dir.rglob('*.rst'))

        # First pass: collect all link targets from all files
        print("Pass 1: Collecting link targets...")
        for rst_file in rst_files:
            if rst_file.name in ('roles.rst', 'version.rst'):
                continue  # Skip utility files
            content = rst_file.read_text(encoding='utf-8')
            self.extract_link_targets(content)

        # Explicit targets win; embedded-URI definitions fill the gaps.
        for ename, eurl in self.embedded_targets.items():
            self.link_targets.setdefault(ename, eurl)

        print(f"  Found {len(self.link_targets)} external link targets")
        print(f"  Found {len(self.anchor_map)} internal anchors")

        # Reset stats for actual conversion
        self.stats = ConversionStats()

        # Second pass: convert files
        print("\nPass 2: Converting files...")
        for rst_file in rst_files:
            if rst_file.name in ('roles.rst', 'version.rst'):
                continue  # Skip utility files

            # Determine output path
            rel_path = rst_file.relative_to(self.source_dir)
            md_path = self.target_dir / rel_path.with_suffix('.md')

            # Convert
            md_content = self.convert_file(rst_file)

            # Write if not dry run
            if not dry_run:
                md_path.parent.mkdir(parents=True, exist_ok=True)
                md_path.write_text(md_content, encoding='utf-8')
                print(f"  Converted: {rel_path} -> {md_path.name}")
            else:
                print(f"  Would convert: {rel_path}")

        return self.stats


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description='Convert Robot Framework RST documentation to MkDocs Markdown'
    )
    parser.add_argument(
        '--single',
        type=str,
        help='Convert a single file (provide filename or path)'
    )
    parser.add_argument(
        '--source', '-s',
        type=str,
        help='Source directory (default: userguide/src)'
    )
    parser.add_argument(
        '--output', '-o',
        type=str,
        help='Output directory (default: userguide-mkdocs/docs)'
    )
    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='Preview conversion without writing files'
    )
    parser.add_argument(
        '--stats',
        action='store_true',
        help='Print detailed conversion statistics'
    )

    args = parser.parse_args()

    # Set up converter
    source_dir = Path(args.source) if args.source else None
    target_dir = Path(args.output) if args.output else None
    converter = RstToMarkdownConverter(source_dir=source_dir, target_dir=target_dir)

    if args.single:
        # Convert single file
        rst_path = Path(args.single)
        if not rst_path.is_absolute():
            rst_path = converter.source_dir / rst_path

        if not rst_path.exists():
            # Try to find it
            matches = list(converter.source_dir.rglob(f'*{args.single}*'))
            if matches:
                rst_path = matches[0]
            else:
                print(f"Error: File not found: {args.single}")
                sys.exit(1)

        # First collect all link targets
        for rst_file in converter.source_dir.rglob('*.rst'):
            if rst_file.name not in ('roles.rst', 'version.rst'):
                content = rst_file.read_text(encoding='utf-8')
                converter.extract_link_targets(content)

        md_content = converter.convert_file(rst_path)

        if args.dry_run:
            print(f"=== Converted content for {rst_path.name} ===\n")
            print(md_content[:5000])  # Print first 5000 chars
            if len(md_content) > 5000:
                print(f"\n... ({len(md_content) - 5000} more characters)")
        else:
            md_path = rst_path.with_suffix('.md')
            if target_dir:
                md_path = target_dir / md_path.name
            else:
                md_path = converter.target_dir / rst_path.relative_to(converter.source_dir).with_suffix('.md')
            md_path.parent.mkdir(parents=True, exist_ok=True)
            md_path.write_text(md_content, encoding='utf-8')
            print(f"Converted: {rst_path} -> {md_path}")
    else:
        # Convert all files
        converter.convert_all(dry_run=args.dry_run)

    # Print statistics
    if args.stats or args.dry_run:
        print("\n=== Conversion Statistics ===")
        print(f"Files processed: {converter.stats.files_processed}")
        print(f"Custom roles converted: {converter.stats.custom_roles_converted}")
        print(f"Code blocks converted: {converter.stats.code_blocks_converted}")
        print(f"Admonitions converted: {converter.stats.admonitions_converted}")
        print(f"Cross-references converted: {converter.stats.cross_refs_converted}")
        print(f"Tables converted: {converter.stats.tables_converted}")
        print(f"  - Simple tables: {converter.stats.simple_tables_converted}")
        print(f"Literal blocks converted: {converter.stats.literal_blocks_converted}")
        print(f"Raw HTML blocks dedented: {converter.stats.raw_html_blocks_dedented}")
        print(f"Figures converted: {converter.stats.figures_converted}")

        if converter.stats.warnings:
            print("\nWarnings:")
            for warning in converter.stats.warnings:
                print(f"  - {warning}")


if __name__ == '__main__':
    main()
