.PHONY: setup run hw1-run golden creative ollama lmstudio eval hw2-corpus hw2-ingest hw2-step1 hw2-index hw2-eval-retrieval hw2-step2 hw2-rag-demo hw2-step3 hw2-calibrate-judge hw2-eval-rag hw2-step4 hw2-llm hw2-all hw3-eval hw3-mcp hw3-ask hw3-live hw4-check hw4-bench test help

PYTHON ?= .venv/bin/python
PIP ?= .venv/bin/pip

help:
	@echo "make setup               — venv + deps + .env from .env.example"
	@echo "make run                 — HW4 API (uvicorn, Redis or in-memory fakeredis)"
	@echo "make hw4-check           — HW4 pytest and the scripted API gate"
	@echo "make hw3-eval            — HW3 agent gate (22 tasks, offline, no API key)"
	@echo "make hw3-mcp             — start the read-only Jira MCP server on stdio"
	@echo "make hw3-ask Q='...'     — ask the HW3 agent one question (Gemini tool calling when GEMINI_API_KEY is set)"
	@echo "make hw3-live            — three paraphrase probes on Gemini; pending when the key is absent"
	@echo "make hw2-llm             — HW2 live cloud LLM run (requires GEMINI_API_KEY / OPENAI_API_KEY in .env)"
	@echo "make hw2-all             — HW2 full rebuild from raw docs (Steps 1–4)"
	@echo "make hw2-step1..hw2-step4 — run individual HW2 steps"
	@echo "make hw1-run             — HW1 full corpus extraction (Gemini v2, default sampling)"
	@echo "make golden              — HW1 golden set BUGS-41..50"
	@echo "make creative            — HW1 golden set with creative sampling"
	@echo "make ollama / lmstudio   — HW1 local models on golden set"
	@echo "make eval RUN=results/<dir> — HW1 score a run vs golden.json"
	@echo "make test                — run HW1 + HW2 + HW3 + HW4 pytest"

setup:
	python3.11 -m venv .venv || python3 -m venv .venv
	$(PIP) install -r requirements.txt
	@test -f .env || cp .env.example .env
	@echo "Setup ready. Optional: edit .env and set GEMINI_API_KEY for live cloud LLM runs."

run:
	HW4_REDIS=$${HW4_REDIS:-memory} $(PYTHON) -m uvicorn src.hw4.api:app --host 0.0.0.0 --port 8000

hw4-check:
	HW4_REDIS=memory HW4_LLM=fake $(PYTHON) -m pytest tests/test_hw4_api.py tests/test_hw3_agent.py tests/test_hw3_gemini.py -q
	HW4_REDIS=memory $(PYTHON) -m evals.run_hw4

hw4-bench:
	$(PYTHON) -m src.hw4.benchmark

hw3-eval:
	$(PYTHON) -m evals.run_hw3

hw3-mcp:
	$(PYTHON) -m src.hw3.mcp_server

hw3-ask:
	$(PYTHON) main.py --hw3-ask "$(Q)"

hw3-live:
	$(PYTHON) main.py --hw3-live

hw1-run:
	$(PYTHON) main.py --hw1

golden:
	$(PYTHON) main.py --ids BUGS-41 BUGS-42 BUGS-43 BUGS-44 BUGS-45 BUGS-46 BUGS-47 BUGS-48 BUGS-49 BUGS-50

creative:
	$(PYTHON) main.py --sampling creative --ids BUGS-41 BUGS-42 BUGS-43 BUGS-44 BUGS-45 BUGS-46 BUGS-47 BUGS-48 BUGS-49 BUGS-50

ollama:
	$(PYTHON) main.py --config config.ollama.yaml --ids BUGS-41 BUGS-42 BUGS-43 BUGS-44 BUGS-45 BUGS-46 BUGS-47 BUGS-48 BUGS-49 BUGS-50

lmstudio:
	$(PYTHON) main.py --config config.lmstudio.yaml --ids BUGS-41 BUGS-42 BUGS-43 BUGS-44 BUGS-45 BUGS-46 BUGS-47 BUGS-48 BUGS-49 BUGS-50

eval:
	@test -n "$(RUN)" || (echo "Usage: make eval RUN=results/<dir>"; exit 1)
	$(PYTHON) -c "from pathlib import Path; from src.evaluate import compare_run; import json; print(json.dumps(compare_run(Path('$(RUN)')), indent=2))"

hw2-corpus:
	$(PYTHON) scripts/build_hw2_corpus.py

hw2-ingest:
	$(PYTHON) -m src.hw2.ingest

hw2-step1: hw2-corpus hw2-ingest

hw2-index:
	$(PYTHON) -m src.hw2.index

hw2-eval-retrieval:
	$(PYTHON) -m src.hw2.eval_retrieval

hw2-step2: hw2-index hw2-eval-retrieval

hw2-rag-demo:
	$(PYTHON) -m src.hw2.rag --demo

hw2-step3: hw2-index hw2-rag-demo

hw2-calibrate-judge:
	$(PYTHON) -m src.hw2.calibrate_judge --min-agreement 0.85

hw2-eval-rag:
	$(PYTHON) -m evals.run_evals --min-overall-score 0.85 --min-faithfulness 0.90 --min-abstention-accuracy 0.90 --min-judge-agreement 0.85

hw2-step4: hw2-index hw2-calibrate-judge hw2-eval-rag

hw2-llm:
	$(PYTHON) main.py --hw2-llm

hw2-all: hw2-step1 hw2-step2 hw2-rag-demo hw2-eval-rag

test:
	$(PYTHON) -m pytest tests -q
