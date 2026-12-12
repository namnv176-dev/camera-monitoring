# Stream each video file in $(VIDEO_DIR) to MediaMTX over RTSP with ffmpeg.
# One video file = one stream:  video/door.mp4 -> rtsp://127.0.0.1:8554/door
#
#   make up                        start MediaMTX (docker compose)
#   make down                      stop all streams and MediaMTX
#
#   make stream start [name...]    start streams (default: one per video file)
#   make stream start N=5          only the first 5 files (sorted by name)
#   make stream stop [name...]     stop streams (default: all)
#   make stream restart [name...]  stop then start
#   make stream status [name...]   show which streams are running
#   make stream list               show file -> RTSP URL mapping
#   make stream paths              ask the MediaMTX API which paths are live
#   make stream logs <name>        follow the ffmpeg log of one stream
#
# Backend (needs: cp backend/.env.example backend/.env, and Postgres up):
#   make be-install                uv sync
#   make be-migrate                alembic upgrade head
#   make be-dev                    uvicorn with --reload on 127.0.0.1:8000
#   make be-test                   pytest -q
#   make be-lint                   ruff check
#
# Backend in Docker (GStreamer + PyGObject; MEDIA_ENABLED=true):
#   make be-docker-build           build the backend image
#   make be-docker-up              run the backend (uvicorn --reload) on 127.0.0.1:8000
#   make be-docker-migrate         alembic upgrade head inside the image
#   make be-docker-test            pytest -q inside the image (includes tests/media)
#
# Frontend:
#   make fe-install                npm install
#   make fe-dev                    Vite dev server (installs deps first if missing)

SHELL := /bin/bash

VIDEO_DIR   ?= video
VIDEO_EXTS  ?= mp4 mkv mov avi ts flv
RTSP_URL    ?= rtsp://127.0.0.1:8554
API_URL     ?= http://127.0.0.1:9997
N           ?=
FFMPEG      ?= ffmpeg
# The videos are H264, so copy the video track without re-encoding and drop audio.
# Override to re-encode, e.g. FFMPEG_OPTS="-c:v libx264 -preset veryfast -tune zerolatency -an"
FFMPEG_OPTS ?= -c:v copy -an
LOGLEVEL    ?= warning
# 1 = restart ffmpeg if it exits (e.g. MediaMTX restarted); 0 = run once
RESTART     ?= 1
RUN_DIR     ?= .run
BACKEND_DIR ?= backend
FRONTEND_DIR ?= frontend

ALL_VIDEOS := $(sort $(foreach e,$(VIDEO_EXTS),$(wildcard $(VIDEO_DIR)/*.$(e))))
VIDEOS     := $(if $(strip $(N)),$(wordlist 1,$(N),$(ALL_VIDEOS)),$(ALL_VIDEOS))
NAMES      := $(basename $(notdir $(VIDEOS)))
ALL_NAMES  := $(basename $(notdir $(ALL_VIDEOS)))

# --- "make stream <action> [name...]" ---------------------------------------
# Words after "stream" are goals to make; capture them and give them an empty
# rule so make does not try to build them.
STREAM_ACTIONS := start stop restart status list paths logs
ifeq (stream,$(firstword $(MAKECMDGOALS)))
  STREAM_ARGS   := $(wordlist 2,$(words $(MAKECMDGOALS)),$(MAKECMDGOALS))
  STREAM_ACTION := $(firstword $(STREAM_ARGS))
  STREAM_NAMES  := $(wordlist 2,$(words $(STREAM_ARGS)),$(STREAM_ARGS))
  ifneq ($(STREAM_ARGS),)
    $(eval $(STREAM_ARGS):;@:)
  endif
endif

# Names chosen on the command line (passed to the sub-make as SELECT)
SELECT ?=

PATHS_PY := import json,sys; d=json.load(sys.stdin); \
	[print("  %-12s ready=%s readers=%d" % (p["name"], p["ready"], len(p.get("readers") or []))) for p in d["items"]]; \
	print("Live paths: %d" % d["itemCount"])

.DEFAULT_GOAL := help
.PHONY: help up down stream be-install be-migrate be-dev be-test be-lint be-docker-build be-docker-up be-docker-migrate be-docker-test fe-install fe-dev _start _stop _restart _status _list _paths _logs

help:
	@sed -n '2,34s/^# \{0,1\}//p' $(firstword $(MAKEFILE_LIST))
	@echo
	@echo "Found $(words $(ALL_VIDEOS)) video(s) in $(VIDEO_DIR)/, N=$(or $(N),all) -> $(words $(NAMES)) stream(s)"

up:
	docker compose up -d

down: _stop
	docker compose down

stream:
	@case "$(STREAM_ACTION)" in \
		"") $(MAKE) --no-print-directory help ;; \
		$(subst $() ,|,$(STREAM_ACTIONS))) \
			$(MAKE) --no-print-directory _$(STREAM_ACTION) SELECT="$(STREAM_NAMES)" ;; \
		*) echo "Unknown action '$(STREAM_ACTION)'. Actions: $(STREAM_ACTIONS)"; exit 1 ;; \
	esac

# --- backend ------------------------------------------------------------------

be-install:
	cd $(BACKEND_DIR) && uv sync

be-migrate:
	cd $(BACKEND_DIR) && uv run alembic upgrade head

be-dev:
	cd $(BACKEND_DIR) && uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000

be-test:
	cd $(BACKEND_DIR) && uv run pytest -q

be-lint:
	cd $(BACKEND_DIR) && uv run ruff check

# --- backend in Docker ----------------------------------------------------------

BE_DOCKER_RUN := docker compose --profile backend run --rm --no-deps backend uv run --no-sync

be-docker-build:
	docker compose --profile backend build backend

be-docker-up:
	docker compose --profile backend up backend

be-docker-migrate:
	$(BE_DOCKER_RUN) alembic upgrade head

# MEDIA_ENABLED=false: the regular app fixture must not start a real GLib thread for every test; the
# media tests build their own bridge (and flip the flag themselves for the lifespan test).
be-docker-test:
	docker compose --profile backend run --rm --no-deps -e MEDIA_ENABLED=false backend uv run --no-sync pytest -q

# --- frontend -----------------------------------------------------------------

fe-install:
	cd $(FRONTEND_DIR) && npm install

# Order-only prerequisite on node_modules: install once on a fresh checkout,
# but don't re-run npm install on every dev start.
fe-dev: | $(FRONTEND_DIR)/node_modules
	cd $(FRONTEND_DIR) && npm run dev

$(FRONTEND_DIR)/node_modules:
	cd $(FRONTEND_DIR) && npm install

# --- internal targets (use "make stream <action>") --------------------------

$(RUN_DIR):
	@mkdir -p $@

_start: $(addprefix _start-,$(or $(SELECT),$(NAMES)))
	@echo "Started $(words $(or $(SELECT),$(NAMES))) stream(s). Check with: make stream status"

_start-%: | $(RUN_DIR)
	@f="$(firstword $(filter $(VIDEO_DIR)/$*.%,$(ALL_VIDEOS)))"; \
	if [ -z "$$f" ]; then echo "No video named '$*' in $(VIDEO_DIR)/"; exit 1; fi; \
	pidf="$(RUN_DIR)/$*.pid"; \
	if [ -f "$$pidf" ] && kill -0 "$$(cat $$pidf)" 2>/dev/null; then \
		echo "[$*] already running (pid $$(cat $$pidf))"; exit 0; \
	fi; \
	cmd='$(FFMPEG) -hide_banner -nostdin -loglevel $(LOGLEVEL) -re -stream_loop -1 -fflags +genpts \
		-i "'"$$f"'" $(FFMPEG_OPTS) -f rtsp -rtsp_transport tcp "$(RTSP_URL)/$*"'; \
	if [ "$(RESTART)" = 1 ]; then \
		loop="while :; do $$cmd; echo \"[\$$(date +%T)] ffmpeg exited (\$$?), restarting in 2s\"; sleep 2; done"; \
	else loop="exec $$cmd"; fi; \
	setsid bash -c "$$loop" > "$(RUN_DIR)/$*.log" 2>&1 < /dev/null & \
	echo $$! > "$$pidf"; \
	echo "[$*] $$f -> $(RTSP_URL)/$*"

_stop: $(addprefix _stop-,$(or $(SELECT),$(ALL_NAMES)))

_stop-%:
	@pidf="$(RUN_DIR)/$*.pid"; \
	if [ -f "$$pidf" ]; then \
		pid=$$(cat "$$pidf"); \
		kill -- -"$$pid" 2>/dev/null || kill "$$pid" 2>/dev/null || true; \
		rm -f "$$pidf"; echo "[$*] stopped"; \
	fi

_restart:
	@$(MAKE) --no-print-directory _stop
	@$(MAKE) --no-print-directory _start

_status:
	@running=0; names="$(or $(SELECT),$(ALL_NAMES))"; \
	for n in $$names; do \
		pidf="$(RUN_DIR)/$$n.pid"; \
		if [ -f "$$pidf" ] && kill -0 "$$(cat $$pidf)" 2>/dev/null; then \
			printf "  %-12s running  %s/%s\n" "$$n" "$(RTSP_URL)" "$$n"; running=$$((running+1)); \
		else \
			printf "  %-12s stopped\n" "$$n"; \
		fi; \
	done; \
	echo "Running: $$running/$$(wc -w <<< "$$names")"

_list:
	@$(foreach v,$(VIDEOS),echo "$(v) -> $(RTSP_URL)/$(basename $(notdir $(v)))";)
	@echo "Total: $(words $(VIDEOS)) stream(s)"

_paths:
	@curl -fsS "$(API_URL)/v3/paths/list" | python3 -c '$(PATHS_PY)'

_logs:
	@test $(words $(SELECT)) -eq 1 || { echo "Usage: make stream logs <name>"; exit 1; }
	tail -f "$(RUN_DIR)/$(SELECT).log"
