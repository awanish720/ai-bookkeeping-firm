---
title: AI Bookkeeping Firm
emoji: 🧾
colorFrom: green
colorTo: blue
sdk: docker
app_port: 7860
pinned: false
license: mit
short_description: GST draft from bill photos. Synthetic-data demo.
---

# AI Bookkeeping Firm (demo)

An AI bookkeeping agent for small Indian GST traders. It reads bill images, checks them with plain-Python
validators, posts the good ones to a ledger, sends doubtful ones to a human review queue, and drafts a
GSTR-3B-style return. **The agent prepares; it never files.**

This Space is a demo with **synthetic bills only** (fictional shops and GSTINs). The ledger is rebuilt from
60 bundled bills when the Space starts, every visitor gets a private copy, and a restart resets everything.
Gemini API keys are Space secrets and are never part of the image.

Source code, evals and the full README live in the project's GitHub repository.
