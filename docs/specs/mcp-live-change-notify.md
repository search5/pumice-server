# MCP 도구 변경의 실시간 알림 명세

## 배경과 문제

Obsidian 플러그인이 파일을 올리거나 지우면, 동기화 서비스는 같은 vault에 연결된 다른 기기에
WebSocket `push` 프레임으로 변경을 바로 알립니다. 이 알림은 `ChangeNotifier.notify_change(owner,
vault_id, file_meta)`가 담당합니다.

MCP 도구(`write_note`, `delete_note`, `rename_note`)는 파일, 메타데이터, 변경 기록(`record_change`)을
정상적으로 저장하지만 `notify_change`를 호출하지 않습니다. 그래서 연결된 다른 기기는 다음 동기화 때
(재연결 시 따라잡기, 다음 Delta) 변경을 받을 때까지 이전 내용을 봅니다.

## 목표

MCP 도구가 노트를 바꾸고 저장이 끝나면, 동기화 서비스와 같은 방식으로 같은 vault에 연결된 모든
기기에 `push` 프레임이 나갑니다.

## 범위

- 대상 도구: `write_note`, `delete_note`, `rename_note`. 읽기 도구는 해당 없음.
- 알림의 내용과 형식은 기존 `push`와 같습니다(`path`, `modified_at_ms`, `size_bytes`, `content_hash`,
  `is_deleted`). 클라이언트와 WebSocket 프로토콜은 바꾸지 않습니다.
- 단일 프로세스 가정은 `ChangeNotifier`와 같습니다(여러 인스턴스 확장은 이 명세의 범위가 아닙니다).

## 설계

1. `McpResource`가 선택 인자 `change_notifier`를 받습니다(없으면 알림 없이 지금과 같이 동작).
   `main.py`는 동기화 서비스와 같은 `ChangeNotifier` 인스턴스를 넘깁니다.
2. 도구 호출 경로에 알림 함수 `notify(owner_username, vault_id, meta)`를 전달합니다.
   `McpResource` → `dispatch_tool_call` → `mcp_tools.write_note/delete_note/rename_note`의 선택 인자입니다.
   없으면(`None`) 아무것도 하지 않습니다. 테스트는 가짜 함수를 넘겨 확인합니다.
3. 알림 시점: 각 도구의 저장(메타데이터와 변경 기록 커밋)이 성공한 직후이며, 실패하거나 예외가 나면
   알리지 않습니다. `ChangeNotifier`는 `reactor.callFromThread`로 보내므로 작업 스레드에서 불러도
   안전하고, 호출은 기다리지 않습니다.
4. 알림 내용은 해당 도구가 `record_change`에 기록하는 `meta`와 같은 값입니다.
   - `write_note`: 저장한 노트의 `meta`(`is_deleted=False`) 한 건.
   - `delete_note`: 삭제 표시(`is_deleted=True`) `meta` 한 건.
   - `rename_note`: 옛 경로의 삭제 표시 한 건과 새 경로의 `meta` 한 건, 총 두 건(기록과 같은 순서).
5. 알림 함수의 오류는 도구의 결과를 바꾸지 않습니다. 이미 저장이 끝났으므로 예외를 로그에 남기고
   삼킵니다(변경은 다음 동기화 때 어차피 전달됩니다).

## 하지 않는 것

- 읽기 도구, 목록 도구는 알리지 않습니다.
- 알림이 가지 못한 기기를 위한 재전송은 만들지 않습니다. 기존의 변경 기록 따라잡기가 그 역할을 합니다.
- 변경이 없는 호출(예: 같은 내용으로 다시 쓰기)을 건너뛰는 최적화는 하지 않습니다. 쓰기 도구는 가끔만
  호출되므로 단순하게 성공하면 항상 알립니다.

## 완료 조건

- `write_note`, `delete_note`, `rename_note`가 성공하면 알림 함수가 위 내용대로 정확히 한 번(이름 변경은
  두 번) 불리고, 실패하면 불리지 않습니다.
- 알림 함수가 예외를 던져도 도구는 성공 결과를 돌려줍니다.
- 알림 함수가 없을 때(`None`) 기존 동작이 그대로입니다.
- 통합 확인: 실제 `ChangeNotifier`에 구독한 WebSocket 세션이 MCP 쓰기 직후 `push` 프레임을 받습니다.
- 기존 테스트가 모두 통과하고 세 DB 전체 스위트가 통과합니다.
- README(영문, 한글)의 MCP 한계 설명과 변경 기록을 갱신합니다.
