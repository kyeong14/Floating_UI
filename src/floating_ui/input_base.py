"""공통 입력 주입 백엔드 추상 인터페이스 (InputBackend).

모니터/영역 모드(UInputController)와 창 단위 공유 모드(PortalRemoteDesktopInput)가
동일한 계약을 구현하여 데몬에서 투명하게 교체·주입할 수 있도록 정의합니다.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class InputBackend(Protocol):
    """마우스·키보드 입력 주입 백엔드 공통 프로토콜."""

    coord_space: str

    @property
    def cursor_pos(self) -> tuple[int, int]: ...

    def move_abs(self, x: int, y: int) -> tuple[int, int]: ...

    def click(
        self,
        button: str = "left",
        count: int = 1,
        modifiers: list[str] | None = None,
        hold_ms: int = 25,
        interval_ms: int = 55,
    ) -> None: ...

    def mouse_down(self, button: str = "left") -> None: ...

    def mouse_up(self, button: str = "left") -> None: ...

    def scroll(self, dx: int = 0, dy: int = 0) -> None: ...

    def press_key(self, keys: list[str] | str, hold_ms: int = 50) -> None: ...

    def type_text(
        self,
        text: str,
        interval_ms: int = 15,
        submit: bool = False,
    ) -> None: ...

    def release_all(self) -> None: ...

    def close(self) -> None: ...
