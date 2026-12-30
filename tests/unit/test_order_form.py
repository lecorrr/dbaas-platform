"""The order form for Kubernetes and the program for the operator say the same about what is on offer."""

import re
from pathlib import Path
from typing import Any

import yaml
from unit.core.examples import MADE_BY_CLOUDNATIVE_PG, NOON, archive, database, pod

from dbaas.core import check, customer, redis
from dbaas.core.model import IMAGES, PLANS, Engine, Role
from dbaas.core.state import Progress, judge

FORM = Path(__file__).parents[2] / "deploy" / "platform" / "databases.yaml"

# What a customer has before there is any database.
ALREADY_THERE = {("ServiceAccount", "default"), ("ConfigMap", "kube-root-ca.crt")}


def order_form() -> dict[str, Any]:
    (crd,) = (each for each in yaml.safe_load_all(FORM.read_text()) if each["kind"] == "CustomResourceDefinition")
    form: dict[str, Any] = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]
    return form


def test_customers_can_order_exactly_what_the_platform_knows() -> None:
    spec = order_form()["properties"]["spec"]
    assert spec["properties"]["engine"]["enum"] == list(Engine)
    assert spec["properties"]["plan"]["enum"] == list(PLANS)
    rule = spec["x-kubernetes-validations"][0]["rule"]
    postgresql, redis = (re.findall(r"'(\d+)'", part) for part in rule.split(":"))
    assert {(Engine.POSTGRESQL, version) for version in postgresql} | {
        (Engine.REDIS, version) for version in redis
    } == IMAGES.keys()


def test_kubernetes_forgets_nothing_of_what_the_operator_says() -> None:
    """It would drop a field that is not in the form, without a word."""
    status = judge(database(), [pod("carts-0", Role.PRIMARY)], {}, NOON, Progress(failure="its disk is full"))
    known = order_form()["properties"]["status"]["properties"]
    assert status.keys() - known.keys() == set()
    assert status["conditions"][0].keys() == known["conditions"]["items"]["properties"].keys()


def parts(engine: Engine) -> set[tuple[str, str, str]]:
    """The kind of everything that a database consists of, and what comes before and after the database's name."""
    example = database(name="NAME")
    ours = customer.access_to_password(example)
    others = MADE_BY_CLOUDNATIVE_PG
    if engine is Engine.REDIS:
        ours += [*redis.server_services(example), *redis.customer_services(example), redis.initialised_mark(example)]
        ours += redis.secrets(example, customer_password="theirs", platform_password="ours")
        ours += redis.workload(example, [], {}, "archiver:1")
        # What Kubernetes makes for a StatefulSet.
        others = {
            (kind, begin, f"-{number}")
            for kind, begin in (("Pod", ""), ("PersistentVolumeClaim", "data-"))
            for number in range(10)
        }
    return others | {(each["kind"], *each["metadata"]["name"].split("NAME")) for each in ours}


def form_takes(name: str) -> bool:
    rules = " ".join(each["rule"] for each in order_form()["x-kubernetes-validations"])
    (longest,) = re.findall(r"self\.metadata\.name\.size\(\) <= (\d+)", rules)
    patterns = re.findall(r"(!?)self\.metadata\.name\.matches\('(.+?)'\)", rules)
    assert len(patterns) == 2
    fits = all((re.fullmatch(pattern, name) is None) == (negation == "!") for negation, pattern in patterns)
    return fits and len(name) <= int(longest)


def test_no_part_of_a_database_has_the_name_of_something_else() -> None:
    """Two databases would take it from each other for ever, together with the rights or the disk behind it."""
    everybody_has = [*customer.boundaries("shop"), customer.quota("shop")]
    taken = ALREADY_THERE | {(each["kind"], each["metadata"]["name"]) for each in everybody_has}
    taken |= {(kind, f"{begin}orders{end}") for engine in Engine for kind, begin, end in parts(engine)}
    # The names with which a second database would make something that is there already.
    colliding = {
        name[len(begin) : len(name) - len(end)]
        for kind, name in taken
        for engine in Engine
        for its_kind, begin, end in parts(engine)
        if kind == its_kind and name.startswith(begin) and name.endswith(end)
    }
    assert colliding >= {"orders", "orders-app", "orders-primary", "data-orders", "customer", "default"}
    assert {name for name in colliding if form_takes(name)} == {"orders"}


def test_nobody_can_order_a_database_with_the_name_of_what_a_check_restores() -> None:
    name = check.scratch_metadata(archive(uid="0a1b2c3d-1111-4222-8333-444455556666"))["name"]
    assert form_takes("orders")
    assert not form_takes(name)
