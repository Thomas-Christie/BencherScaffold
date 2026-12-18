"""Tier 2: BencherClient.get_benchmark_metadata against a recording stub."""

import grpc
import pytest

from bencherscaffold.protoclasses.bencher_pb2 import (
    BenchmarkMetadata,
    BenchmarkType,
    ConstraintSpec,
    ConstraintType,
    ObjectiveSpec,
)


def _rich_metadata():
    """Metadata exercising every field, with non-default values throughout."""
    return BenchmarkMetadata(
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


class TestRequestContents:
    def test_name_is_passed_through(self, make_client):
        client = make_client()
        client.get_benchmark_metadata("my-benchmark")
        assert client.stub.metadata_requests[0].name == "my-benchmark"

    def test_returns_the_whole_metadata(self, make_client):
        """get_benchmark_metadata hands back the message, not a scalar."""
        metadata = _rich_metadata()
        client = make_client(metadata_script=[metadata])
        result = client.get_benchmark_metadata("constrained-bench")
        assert isinstance(result, BenchmarkMetadata)
        assert result == metadata

    def test_optional_bounds_keep_their_presence(self, make_client, make_metadata):
        """An explicit upper=0.0 must not collapse into 'absent'.

        optional fields have explicit presence, so 0.0 is a real bound, not the
        proto3 default; this pins that the client preserves it.
        """
        client = make_client(metadata_script=[_rich_metadata()])
        result = client.get_benchmark_metadata("constrained-bench")
        g0, g1 = result.constraints
        assert g0.HasField("upper") and g0.upper == 0.0
        assert not g0.HasField("lower")
        assert g1.HasField("lower") and g1.HasField("upper")
        f0, f1 = result.objectives
        assert f0.HasField("reference_point_coordinate")
        assert f0.reference_point_coordinate == -1.5
        assert f1.HasField("reference_point_coordinate")
        assert f1.reference_point_coordinate == -1.0

        # Absent case: a benchmark with no reference point at all (a
        # single-objective problem has none) reads the optional field as
        # unset, not as the proto3 default 0.0.
        client = make_client(metadata_script=[make_metadata()])
        result = client.get_benchmark_metadata("bench")
        assert not result.objectives[0].HasField("reference_point_coordinate")


class TestRetryLoop:
    def test_success_on_first_try_does_not_sleep(
        self, make_client, make_metadata, sleeps
    ):
        client = make_client(metadata_script=[make_metadata()], max_retries=5)
        result = client.get_benchmark_metadata("bench")
        assert result.name == "bench"
        assert client.stub.metadata_calls == 1
        assert sleeps == []

    def test_transient_error_retries_until_success(
        self, make_client, make_metadata, sleeps, make_rpc_error
    ):
        client = make_client(
            metadata_script=[
                make_rpc_error(grpc.StatusCode.UNAVAILABLE),
                make_rpc_error(grpc.StatusCode.UNAVAILABLE),
                make_metadata(),
            ],
            max_retries=5,
            wait_time=2,
        )
        result = client.get_benchmark_metadata("bench")
        assert result.name == "bench"
        assert client.stub.metadata_calls == 3
        assert sleeps == [2, 2]

    def test_reraises_after_exhausting_retries(
        self, make_client, sleeps, make_rpc_error
    ):
        client = make_client(
            metadata_script=[make_rpc_error(grpc.StatusCode.UNAVAILABLE)], max_retries=3
        )
        with pytest.raises(grpc.RpcError):
            client.get_benchmark_metadata("bench")
        assert client.stub.metadata_calls == 3
        assert len(sleeps) == 2

    def test_non_transient_error_fails_fast(self, make_client, sleeps, make_rpc_error):
        """NOT_FOUND is permanent: no retries, no sleeps, one call only."""
        client = make_client(
            metadata_script=[make_rpc_error(grpc.StatusCode.NOT_FOUND)], max_retries=5
        )
        with pytest.raises(grpc.RpcError) as excinfo:
            client.get_benchmark_metadata("bench")
        assert excinfo.value.code() == grpc.StatusCode.NOT_FOUND
        assert client.stub.metadata_calls == 1
        assert sleeps == []

    def test_error_without_status_code_is_retried(
        self, make_client, make_metadata, sleeps
    ):
        client = make_client(
            metadata_script=[grpc.RpcError(), make_metadata()], max_retries=5
        )
        result = client.get_benchmark_metadata("bench")
        assert result.name == "bench"
        assert client.stub.metadata_calls == 2
        assert len(sleeps) == 1

    def test_non_rpc_error_propagates_immediately(self, make_client, sleeps):
        client = make_client(metadata_script=[ValueError("boom")], max_retries=5)
        with pytest.raises(ValueError, match="boom"):
            client.get_benchmark_metadata("bench")
        assert client.stub.metadata_calls == 1
        assert sleeps == []
