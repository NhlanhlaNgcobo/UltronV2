# Provenance

Copied from https://github.com/Motionsites-AI/claude-skill at commit a57e6d245ec4982fd804db5ac38711569bdfd094 (2026-11-23), at the user's request, as a design reference for the UltronV2 frontend.

Included: SKILL.md, references/ (craft rules, techniques, review checklist), scripts/shoot.py (Playwright screenshot + QA). These are MIT-licensed; see LICENSE.
Excluded: examples/ and media/ (prompts and media remain copyright MotionSites; not needed for a dashboard).

Usage rules for UltronV2:
- Apply craft.md tokens and discipline, surfaces/buttons and layout techniques, review.md checklist, and the shoot-then-fix loop.
- Do NOT load remote media, background videos or third-party CDN assets in the dashboard; it must work fully offline against the local backend. Self-host fonts or use system fonts.
- Data legibility (money, risk, mode badges) beats motion; honour prefers-reduced-motion.
- shoot.py was reviewed: it only screenshots a given URL/file with Playwright and prints a QA report.
