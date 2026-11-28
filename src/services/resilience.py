import threading
import time
from collections.abc import Callable


class CircuitBreaker:
    """Chặn gọi lặp vào một endpoint đang hỏng, theo kiểu closed/open/half-open.

    Vì sao cần: retry đã xử lý lỗi thoáng qua, nhưng retry không giúp gì khi
    provider chết hẳn (key bị thu hồi, hết quota ngày, gateway sập) — chỉ làm
    MỌI request sau đó trả giá timeout trước khi chuyển sang provider dự phòng.
    Breaker biến "chờ timeout rồi fallback" thành "fallback ngay" sau N lần lỗi.

    An toàn luồng vì `fpt_client` chạy trong thread pool: mọi thao tác đi qua
    một lock, và "probe" ở trạng thái half-open chỉ cho đúng một request thử lại
    để một loạt request đồng thời không cùng đập vào provider còn đang hỏng.
    """

    def __init__(
        self,
        name: str,
        failure_threshold: int = 3,
        cooldown_s: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.name = name
        self._threshold = max(1, failure_threshold)
        self._cooldown = max(0.0, cooldown_s)
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at: float | None = None
        self._probe_in_flight = False

    def allow(self) -> bool:
        """Có được gọi endpoint này ngay bây giờ không."""
        with self._lock:
            if self._opened_at is None:
                return True
            if self._clock() - self._opened_at < self._cooldown:
                return False
            if self._probe_in_flight:
                return False
            self._probe_in_flight = True
            return True

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None
            self._probe_in_flight = False

    def record_failure(self) -> None:
        with self._lock:
            self._probe_in_flight = False
            self._failures += 1
            # Probe sau cooldown mà hỏng thì mở lại và tính cooldown từ đầu.
            if self._opened_at is not None or self._failures >= self._threshold:
                self._opened_at = self._clock()

    def release_probe(self) -> None:
        """Trả lại lượt probe khi lỗi KHÔNG phải do provider (không tính là thử lại)."""
        with self._lock:
            self._probe_in_flight = False

    @property
    def state(self) -> str:
        with self._lock:
            if self._opened_at is None:
                return "closed"
            if self._clock() - self._opened_at < self._cooldown:
                return "open"
            return "half_open"
