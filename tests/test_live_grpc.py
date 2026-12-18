"""Tier 3a: a real gRPC server, a real BencherClient, over TCP and a unix socket.

BencherClient talks to /Bencher/evaluate_point, so these tests pair it with a
BencherServicer. GRCPService/DualStackGRCPService serve the *different*
/SecondLevelBencher/evaluate_point service and would answer UNIMPLEMENTED here.
"""

import grpc
import pytest

from bencherscaffold.client import BencherClient
from bencherscaffold.protoclasses.bencher_pb2 import (
    BenchmarkMetadata,
    BenchmarkType,
    ConstraintSpec,
    ConstraintType,
    ConstraintValue,
    ObjectiveSpec,
    Value,
    ValueType,
)


def _client(address, port):
    client = BencherClient(address=address, port=port, max_retries=3, wait_time=0)
    # Wait for the subchannel so the first RPC cannot race it and silently
    # consume a retry, which would make request counting non-deterministic.
    grpc.channel_ready_future(client.channel).result(timeout=15)
    return client


def _point():
    return [
        Value(type=ValueType.CONTINUOUS, value=1.0),
        Value(type=ValueType.CONTINUOUS, value=2.0),
    ]


def test_roundtrip_over_tcp(tcp_server):
    with tcp_server() as (servicer, port):
        client = _client("127.0.0.1", port)
        try:
            result = client.evaluate_point("live-bench", _point())
        finally:
            client.channel.close()

    assert result.objectives[0].value == 44.0  # 42.0 + two values
    assert len(servicer.requests) == 1
    request = servicer.requests[0]
    assert request.benchmark.name == "live-bench"
    assert request.benchmark.type == BenchmarkType.PURELY_CONTINUOUS
    assert [v.value for v in request.point.values] == [1.0, 2.0]


def test_mixed_point_reaches_the_server_as_mixed(tcp_server):
    point = [
        Value(type=ValueType.CONTINUOUS, value=1.0),
        Value(type=ValueType.BINARY, value=1.0),
    ]
    with tcp_server() as (servicer, port):
        client = _client("127.0.0.1", port)
        try:
            client.evaluate_point("live-bench", point)
        finally:
            client.channel.close()

    assert servicer.requests[0].benchmark.type == BenchmarkType.MIXED


def test_real_retry_recovers_from_server_errors(tcp_server):
    """Exercises the grpc.RpcError retry path through real serialization."""
    with tcp_server(fail_times=2) as (servicer, port):
        client = _client("127.0.0.1", port)
        try:
            result = client.evaluate_point("live-bench", _point())
        finally:
            client.channel.close()

    assert result.objectives[0].value == 44.0
    assert len(servicer.requests) == 3


def test_retries_exhausted_against_a_real_server(tcp_server):
    with tcp_server(fail_times=99) as (servicer, port):
        client = _client("127.0.0.1", port)
        try:
            with pytest.raises(grpc.RpcError):
                client.evaluate_point("live-bench", _point())
        finally:
            client.channel.close()

    assert len(servicer.requests) == 3  # max_retries=3


def test_roundtrip_over_unix_socket(unix_server):
    """Covers the grpc_target unix: passthrough branch end to end."""
    with unix_server() as (servicer, target):
        client = _client(target, 0)
        try:
            result = client.evaluate_point("unix-bench", _point())
        finally:
            client.channel.close()

    assert result.objectives[0].value == 44.0
    assert servicer.requests[0].benchmark.name == "unix-bench"


def test_multiple_objectives_survive_the_wire(tcp_server):
    """The change that motivated the flat EvaluationResult: real MOBO responses."""
    with tcp_server(n_objectives=3) as (_servicer, port):
        client = _client("127.0.0.1", port)
        try:
            result = client.evaluate_point("mobo-bench", _point())
        finally:
            client.channel.close()

    assert [(o.name, o.value) for o in result.objectives] == [
        ("f0", 44.0),
        ("f1", 45.0),
        ("f2", 46.0),
    ]


def test_constraints_survive_the_wire(tcp_server):
    constraints = [
        ConstraintValue(name="c1", value=-0.5),
        ConstraintValue(name="c2", value=0.75),
    ]
    with tcp_server(constraints=constraints) as (_servicer, port):
        client = _client("127.0.0.1", port)
        try:
            result = client.evaluate_point("constrained-bench", _point())
        finally:
            client.channel.close()

    assert [(c.name, c.value) for c in result.constraints] == [
        ("c1", -0.5),
        ("c2", 0.75),
    ]
    assert result.objectives[0].value == 44.0


@pytest.mark.parametrize("seed", [None, 0, 7])
def test_random_seed_reaches_the_server(tcp_server, seed):
    with tcp_server() as (servicer, port):
        client = _client("127.0.0.1", port)
        try:
            client.evaluate_point("seeded-bench", _point(), random_seed=seed)
        finally:
            client.channel.close()

    request = servicer.requests[0]
    if seed is None:
        assert not request.HasField("random_seed")
    else:
        assert request.HasField("random_seed")
        assert request.random_seed == seed


def test_metadata_survives_the_wire(tcp_server):
    metadata = BenchmarkMetadata(
        name="constrained-bench",
        dimensions=124,
        type=BenchmarkType.PURELY_CONTINUOUS,
        objectives=[
            ObjectiveSpec(name="f0", reference_point_coordinate=-1.5),
            ObjectiveSpec(name="f1", reference_point_coordinate=-1.0),
        ],
        constraints=[
            ConstraintSpec(name="g0", type=ConstraintType.INEQUALITY, upper=0.0),
            ConstraintSpec(
                name="g1", type=ConstraintType.EQUALITY, lower=-0.01, upper=0.01
            ),
        ],
        stochastic=True,
    )
    with tcp_server(metadata={"constrained-bench": metadata}) as (_servicer, port):
        client = _client("127.0.0.1", port)
        try:
            result = client.get_benchmark_metadata("constrained-bench")
        finally:
            client.channel.close()

    assert result == metadata
    # optional fields keep explicit presence over the wire: upper=0.0 is a real
    # bound, not an absent one (proto3 drops only implicit-presence defaults).
    g0, g1 = result.constraints
    assert g0.HasField("upper") and g0.upper == 0.0
    assert not g0.HasField("lower")
    assert g1.HasField("lower") and g1.HasField("upper")
    assert result.objectives[0].HasField("reference_point_coordinate")


def test_metadata_unknown_name_is_not_found(tcp_server):
    known = BenchmarkMetadata(name="known", dimensions=2)
    with tcp_server(metadata={"known": known}) as (servicer, port):
        client = _client("127.0.0.1", port)
        try:
            with pytest.raises(grpc.RpcError) as excinfo:
                client.get_benchmark_metadata("unknown")
        finally:
            client.channel.close()

    assert excinfo.value.code() == grpc.StatusCode.NOT_FOUND
    # NOT_FOUND is permanent: the client fails fast instead of spending its
    # retry budget (the test client allows max_retries=3).
    assert len(servicer.metadata_requests) == 1
