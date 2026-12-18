import time
from typing import Optional, Sequence

import grpc

from bencherscaffold.dual_stack_service import grpc_target
from bencherscaffold.protoclasses.bencher_pb2 import (
    Benchmark,
    BenchmarkMetadata,
    BenchmarkMetadataRequest,
    BenchmarkRequest,
    BenchmarkType,
    EvaluationResult,
    Point,
    Value,
    ValueType,
)
from bencherscaffold.protoclasses.bencher_pb2_grpc import BencherStub

# Status codes that retrying can never fix: the request itself is wrong or
# refused, so the client fails fast instead of burning its retry budget.
# Everything else (UNAVAILABLE, DEADLINE_EXCEEDED, UNKNOWN, ...) is retried,
# since those may be transient.
_PERMANENT_STATUS_CODES = frozenset(
    {
        grpc.StatusCode.NOT_FOUND,
        grpc.StatusCode.INVALID_ARGUMENT,
        grpc.StatusCode.FAILED_PRECONDITION,
        grpc.StatusCode.OUT_OF_RANGE,
        grpc.StatusCode.ALREADY_EXISTS,
        grpc.StatusCode.UNIMPLEMENTED,
        grpc.StatusCode.PERMISSION_DENIED,
        grpc.StatusCode.UNAUTHENTICATED,
    }
)


def _is_permanent(error: grpc.RpcError) -> bool:
    """Whether retrying this error could never succeed.

    Errors that carry no status code are treated as retryable.
    """
    code = getattr(error, "code", None)
    if code is None:
        return False
    try:
        return code() in _PERMANENT_STATUS_CODES
    except NotImplementedError:
        return False


class BencherClient:
    def __init__(
        self,
        address: str = "127.0.0.1",
        port: int = 50051,
        max_retries: int = 10,
        wait_time: int = 5,
    ):
        """
        Initializes the BencherClient with the given parameters.
        Args:
            address: The address of the server. Can be an IP address/hostname
                or a Unix socket path (e.g. "unix:///tmp/bencher.sock").
            port: The port number of the server. Ignored for Unix sockets.
            max_retries: The maximum number of retries for the request.
            wait_time: The time to wait between retries in seconds.
        """
        self.channel = grpc.insecure_channel(grpc_target(address, port))
        self.stub = BencherStub(self.channel)
        self.max_retries = max_retries
        self.wait_time = wait_time

    def evaluate_point(
        self,
        benchmark_name: str,
        point: Sequence[Value],
        random_seed: Optional[int] = None,
    ) -> EvaluationResult:
        """
        Evaluates a point in the benchmark space.
        This method sends a request to the server to evaluate a specific point in the benchmark space.
        Transient errors (e.g. UNAVAILABLE while a server starts) are retried up to
        the maximum number of retries specified; errors with a permanent status
        code (e.g. NOT_FOUND for an unknown benchmark) are raised immediately.
        If the request still fails after the maximum number of retries, the last
        exception encountered is raised.
        The point must be a sequence of floats, and its length must match the number of dimensions of the benchmark.

        Args:
            benchmark_name: The name of the benchmark to evaluate.
            point:  A sequence of floats representing the point in the benchmark space to evaluate.
            random_seed: An optional seed to use for any stochasticity in the benchmark
                evaluation. If omitted, the benchmark is free to evaluate
                non-deterministically.

        Returns:
            The full EvaluationResult: one ObjectiveValue per objective the benchmark
            reports (so multi-objective benchmarks are expressible), plus one
            ConstraintValue per constraint. A constraint value is reported raw;
            whether it is feasible depends on the problem's bounds for that
            constraint. A single-objective caller reads ``result.objectives[0].value``.

        """

        if all(p.type == ValueType.CONTINUOUS for p in point):
            benchmark_type = BenchmarkType.PURELY_CONTINUOUS
        elif all(p.type == ValueType.BINARY for p in point):
            benchmark_type = BenchmarkType.PURELY_BINARY
        elif all(p.type == ValueType.INTEGER for p in point):
            benchmark_type = BenchmarkType.PURELY_ORDINAL_INT
        elif all(p.type == ValueType.CATEGORICAL for p in point):
            benchmark_type = BenchmarkType.PURELY_CATEGORICAL
        else:
            benchmark_type = BenchmarkType.MIXED

        benchmark = Benchmark(
            name=benchmark_name,
            type=benchmark_type,
        )

        request = BenchmarkRequest(
            benchmark=benchmark,
            point=Point(
                values=point,
            ),
            random_seed=random_seed,
        )
        for n_retry in range(self.max_retries):
            try:
                response: EvaluationResult = self.stub.evaluate_point(request)
                return response
            except grpc.RpcError as e:
                if _is_permanent(e):
                    raise
                if n_retry < self.max_retries - 1:
                    print(f"Retrying... {n_retry + 1}/{self.max_retries}")
                    time.sleep(self.wait_time)
                else:
                    raise

    def get_benchmark_metadata(
        self,
        benchmark_name: str,
    ) -> BenchmarkMetadata:
        """
        Fetches a benchmark's static metadata.
        This method sends a request to the server for the benchmark's metadata.
        Transient errors are retried up to the maximum number of retries specified;
        errors with a permanent status code are raised immediately.
        The metadata does not change between calls, so callers should fetch it once and cache it.

        Args:
            benchmark_name: The name of the benchmark whose metadata is requested.

        Returns:
            The BenchmarkMetadata.

        Raises:
            grpc.RpcError: If the benchmark name is unknown, the server responds
                with NOT_FOUND, which is raised immediately without retrying.

        """
        request = BenchmarkMetadataRequest(name=benchmark_name)
        for n_retry in range(self.max_retries):
            try:
                response: BenchmarkMetadata = self.stub.get_benchmark_metadata(request)
                return response
            except grpc.RpcError as e:
                if _is_permanent(e):
                    raise
                if n_retry < self.max_retries - 1:
                    print(f"Retrying... {n_retry + 1}/{self.max_retries}")
                    time.sleep(self.wait_time)
                else:
                    raise
