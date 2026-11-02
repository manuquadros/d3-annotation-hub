# API Endpoints

All routes except `/token` require authentication via `Authorization: Bearer <token>` header or an `auth_token` HttpOnly cookie. Admin routes additionally require the `admin` role.

::: ahbackend.api.api
    options:
      filters:
        - "!^get_test_response$"
        - "!^get_response_json$"
        - "!^app$"
        - "!^origins$"
