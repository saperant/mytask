---
project: Website redesign
sprint: Sprint 1
---

A task list to try mytask on (Markdown dialect; the parser reads any section,
token and dependency the plan format defines — see `mytask check`):

## Backend

- [x] Design schema #p0 ~1d @ann ^schema
  - (x) Tables reviewed with the team
- [~] Build API #p1 ~3d @bob ^api
  - depends: ^schema
  - Plan reviewed with the team
  - (x) Returns JSON
    - evidence: "curl /api/widgets | jq ."
  - ( ) Handles errors
- [ ] Write tests ~2d @ann ^tests
  - depends: ^api

## Frontend

- [ ] Build UI #p1 ~5d @cid ^ui
  - depends: ^api
- [ ] User docs ~2d @ann !2026-12-15 ^docs
  - depends: ^ui
- [ ] Deploy ~1d ^deploy
  - blocked-by: ^tests, ^ui
