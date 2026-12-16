# Change validation pipeline. Run `make help` for the list of targets.
#
# Variables you can override:
#   INTENT=examples/good-change.yml   intent file to render and check
#   BUILD=build/good                  where rendered output and results go
#   BASE=origin/main                  git ref the change report compares with
#   CEOS_IMAGE=ceos:4.33.2F           cEOS image tag for the twin

PY      ?= python3
INTENT  ?= intent/lab.yml
BUILD   ?= build
BASE    ?= HEAD
CLAB    ?= sudo containerlab
BATFISH_HOST ?= localhost
export BATFISH_HOST CEOS_IMAGE

ABS_INTENT := $(abspath $(INTENT))
ABS_BUILD  := $(abspath $(BUILD))

.PHONY: help install pull seed render test batfish check lab-up lab-test lab-down report approve deploy pipeline clean

help: ## List targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  make %-10s %s\n", $$1, $$2}'

install: ## Install Python and Ansible dependencies
	$(PY) -m pip install -r requirements.txt

pull: ## Update the intent file from NetBox (needs NETBOX_URL and NETBOX_TOKEN)
	$(PY) -m cvp pull --out $(INTENT)

seed: ## First-time setup: load the intent file into an empty NetBox
	$(PY) -m cvp seed --intent $(INTENT)

render: ## Render hardware configs, Batfish snapshot and Containerlab twin
	ansible-playbook playbooks/render.yml -e intent_file=$(ABS_INTENT) -e build_dir=$(ABS_BUILD)

test: ## Fast checks with no Batfish: intent model, NetBox mapping, gate logic
	$(PY) -m pytest -m "not batfish" -q

batfish: ## Start a local Batfish service in Docker
	docker start batfish 2>/dev/null || docker run -d --name batfish -p 9996:9996 batfish/batfish
	$(PY) -m cvp wait-batfish

check: render ## Gate 1: Batfish analysis of the rendered hardware configs
	@mkdir -p $(BUILD)/results
	CVP_INTENT=$(ABS_INTENT) CVP_BUILD=$(ABS_BUILD) $(PY) -m pytest checks/test_batfish.py -q --junitxml=$(BUILD)/results/batfish.xml

lab-up: render ## Start the Containerlab twin of the lab
	$(CLAB) deploy -t $(BUILD)/lab/topology.clab.yml --reconfigure

lab-test: ## Gate 2: configure the twin and test VLANs, trunks and reachability
	@mkdir -p $(BUILD)/results
	ansible-playbook -i $(BUILD)/lab/inventory.yml playbooks/lab_deploy.yml -e build_dir=$(ABS_BUILD)
	ansible-playbook -i $(BUILD)/lab/inventory.yml playbooks/lab_verify.yml -e build_dir=$(ABS_BUILD)

lab-down: ## Remove the twin
	$(CLAB) destroy -t $(BUILD)/lab/topology.clab.yml --cleanup

report: ## Write the change report: the intent on $(BASE) vs. $(INTENT)
	@mkdir -p $(BUILD)/baseline
	git show $(BASE):intent/lab.yml > $(BUILD)/baseline/intent.yml
	ansible-playbook playbooks/render.yml -e intent_file=$(ABS_BUILD)/baseline/intent.yml -e build_dir=$(ABS_BUILD)/baseline
	$(PY) -m cvp report --before-intent $(BUILD)/baseline/intent.yml --after-intent $(INTENT) \
		--before-build $(BUILD)/baseline --after-build $(BUILD)

approve: ## Gate 3: a person approves the exact configs in $(BUILD)
	$(PY) -m cvp approve --build $(BUILD)

deploy: ## Push approved configs to the switches (dry run unless CONFIRM=yes)
	ansible-playbook -i $(BUILD)/hardware/inventory.yml playbooks/hw_deploy.yml -e build_dir=$(ABS_BUILD) \
		--ask-pass --diff $(if $(filter yes,$(CONFIRM)),,--check)

pipeline: test check lab-up lab-test report ## Run every gate up to approval

clean: ## Delete build output
	rm -rf build
