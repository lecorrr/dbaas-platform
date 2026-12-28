"""The order form for Kubernetes and the program for the operator say the same about what is on offer."""

import re
from pathlib import Path
from typing import Any

import yaml

from dbaas.core.model import IMAGES, PLANS, Engine

FORM = Path(__file__).parents[2] / "deploy" / "platform" / "databases.yaml"


def order_form() -> dict[str, Any]:
    (crd,) = (each for each in yaml.safe_load_all(FORM.read_text()) if each["kind"] == "CustomResourceDefinition")
    form: dict[str, Any] = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]
    return form


def test_customers_can_order_exactly_what_the_platform_knows() -> None:
    properties = order_form()["properties"]
    assert properties["engine"]["enum"] == list(Engine)
    assert properties["plan"]["enum"] == list(PLANS)
    rule = order_form()["x-kubernetes-validations"][0]["rule"]
    postgresql, redis = (re.findall(r"'(\d+)'", part) for part in rule.split(":"))
    assert {(Engine.POSTGRESQL, version) for version in postgresql} | {
        (Engine.REDIS, version) for version in redis
    } == IMAGES.keys()
