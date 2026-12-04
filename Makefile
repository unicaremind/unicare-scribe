PY ?= python3
NODE ?= node

.PHONY: test gates all hash contracts generate-contracts integration
# unittest 运行测试；契约校验另需 dev 依赖 jsonschema，可使用 unicare_env。
# 装了 pytest 的开发机直接 `pytest -q` 也可以，两者都能发现 tests/。
test:
	$(PY) -m unittest discover -s tests -t tests -v

gates:
	$(PY) scripts/check_no_kernel_import.py
	$(PY) scripts/check_template_overlay.py
	$(PY) scripts/check_prompt_hash.py

hash:
	$(PY) scripts/check_prompt_hash.py --write

generate-contracts:
	$(PY) scripts/generate_contracts.py

contracts:
	$(PY) scripts/generate_contracts.py --check
	$(PY) scripts/check_contracts.py

integration:
	$(PY) scripts/check_postgres.py

all: gates contracts test

.PHONY: test-ui
test-ui:
	$(NODE) --test tests/test_review_ui.cjs

.PHONY: serve init-local package-smoke
init-local:
	PYTHONPATH=services/core $(PY) -m unicare_scribe.server --init-local

serve:
	PYTHONPATH=services/core $(PY) -m unicare_scribe.server

.PHONY: serve-qwen
serve-qwen:
	PYTHONPATH=services/core $(PY) -m unicare_scribe.server --dashscope-env .local/scribe/dashscope.env --dashscope-asr --host $${SCRIBE_HOST:-0.0.0.0} --port $${SCRIBE_PORT:-8082} $${SCRIBE_TLS_ARGS:-}

package-smoke:
	$(PY) scripts/smoke_package.py

.PHONY: browser-test
browser-test:
	node --check services/core/unicare_scribe/web/app.js
	node tests/test_browser_privacy.cjs
	node tests/test_browser_state.cjs
