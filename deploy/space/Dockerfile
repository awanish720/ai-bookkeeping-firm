# Hugging Face Docker Space for the AI Bookkeeping Firm UI (demo mode, synthetic data only).
FROM python:3.11-slim

# Spaces run the container as user 1000. The app writes traces and cached summaries under its own folder.
RUN useradd -m -u 1000 user && mkdir -p /home/user/app && chown user:user /home/user/app
ENV HOME=/home/user PATH=/home/user/.local/bin:$PATH PYTHONUNBUFFERED=1
WORKDIR /home/user/app
USER user

COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=user . .

# Demo mode: rebuild the ledger from the bundled bills and the cache; private ledger per visitor.
# GEMINI_API_KEY, GEMINI_MODEL and GEMINI_FALLBACK_MODEL come from the Space secrets at run time.
ENV DEMO_MODE=1
EXPOSE 7860
# Build the demo ledger at start (the container stops with a clear message if it cannot), then serve the UI.
CMD ["sh", "-c", "python -m app.demo && streamlit run app/streamlit_app.py"]
