# StackPad 작업 지침

- 이 PC의 개발 환경은 StackPad의 `StackPad Dev` 패드에서 관리한다.
- 이 PC는 설치판(`%LOCALAPPDATA%\StackPad`)으로 다른 프로젝트의 패드도 운영한다. 로컬 빌드로 설치 폴더를 직접 덮어쓰지 않고, 태그 릴리스를 게시한 뒤 트레이 업데이트로 적용한다.
- 업데이트 후 엔진 버전, 등록된 패드, 인증 설정과 실행 중이던 서비스가 보존됐는지 확인하고 완료를 보고한다.
- 릴리스는 `scripts/release.py`로 게시한다. [GitHub Releases](https://github.com/cloim/StackPad/releases)
