# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.0.1] - 2026-12-28

### Changed

- The bundled API spec is version 3.8.0, and the tool arguments follow it:
  - `sms_and_mms_sender_ids_create` requires `samples`, with 1 to 3 message examples.
  - `sms_and_mms_messages_list` declares `inbound` and `outbound` as the allowed values of `type`.
  - `whatsapp_messages_send` describes each template header and button type separately, with the fields that type requires.
  - `sip_trunks_update` no longer accepts `null` for `allowed_ips`. Send an array or omit it.
  - `cdrs_list` and `cdrs_search` declare the `per_page` default the API applies, `100`.

### Fixed

- `my_numbers_delete` with `ids` and `call_recording_list` with `sip_trunks` work again: the server sends the arguments as `ids[]` and `sip_trunks[]`, the form the Wavix API reads. The argument names don't change.

## [2.0.0] - 2026-12-23

### Added

- The Wavix agent skills from github.com/Wavix/ai are available as MCP resources at `skill://<name>/SKILL.md`, with their reference files under `skill://<name>/references/`. The server fetches them on first use and caches them for 24 hours.
- A client can send the `x-wavix-mcp-source` header to name the plugin it connects through. The value is logged and included in usage analytics. It never changes the tools a connection gets, and a missing or malformed value is ignored.

### Changed

- `call_control_collect` now runs in two steps, because it can play a prompt to the person on the call. The first call plays and collects nothing and returns a preview with a `confirmation_token`; collection starts when the tool is called again with the same arguments and that token. The tool is now marked as destructive.
- `sip_trunks_*` results no longer include the trunk's `access_token`, and `whatsapp_webhooks_*` results no longer include the signing `secret`. A result that had such a field carries `hidden_fields`, a list of `{field, where}` entries that say where the user can see the value.
- The `whatsapp_messages_send` description explains how to fill in carousel templates: one `template.carousel.cards` entry per card, in the template's order, with media that matches the card header. The WhatsApp template tools state that a carousel template can be sent only when its status is `approved`.

### Removed

- **Breaking:** `sip_trunks_create` is no longer a tool, because it takes a password. Create SIP trunks in the Wavix portal or with `POST /v1/trunks`.
- **Breaking:** `two_fa_verification_check` is no longer a tool, because it takes a one-time code. Check codes from your application with `POST /v1/two-fa/verification/{session_id}/check`.
- **Breaking:** `webrtc_tokens_create` is no longer a tool, because it returns a token. Create Wavix Embeddable widget tokens with `POST /v2/webrtc/tokens`.
- **Breaking:** `sip_trunks_update` no longer accepts `password`. Change a SIP trunk's password in the Wavix portal or with `PUT /v1/trunks/{id}`.

## [1.4.4] - 2026-12-09

### Changed

- The hosted server serves the API spec it was released with, bundled in the package, instead of fetching it at startup.
- The startup warning that lists operations without tool hints now points to the OpenAPI spec.

## [1.4.3] - 2026-11-23

### Changed

- `number_validator_get`, `number_validator_create_bulk`, `ten_dlc_brand_appeals_create`, `ten_dlc_brand_vetting_appeals_create` and `link_shortener_create` charge the account balance, so they now run in two steps: the first call charges nothing and returns a preview with a `confirmation_token`, and the action runs when the tool is called again with the same arguments and that token. Their descriptions and previews say the call is charged to the balance, and the server instructions name number validation, 10DLC appeals and short links among the two-step tools and the billed items. For number validation the preview and description say a `format` check is usually free and is charged only when the account has a rate for it.
- The billing list in the server instructions also names media streams of calls, Sender ID registrations, 10DLC Brand and Campaign fees, and transcriptions of calls and audio files.

### Fixed

- The `number_validator_create_bulk` and `number_validator_results_get` descriptions name `request_uuid`, the field an asynchronous bulk validation returns; they named it `request_id`.
- The `number_validator_create_bulk` preview counts only the numbers the API validates and refuses a batch over the API's limit (500 numbers, or 100000 with `async` set to `true`) instead of returning a token for a call that would fail.
- The `ten_dlc_brand_vetting_appeals_create` description names `evp_id` and `vetting_id`, which the API requires to appeal a vetting.

## [1.4.2] - 2026-11-23

### Added

- Choose which toolsets a connection offers with `?toolsets=` in the connection URL, for example `https://mcp.wavix.com/mcp?toolsets=numbers,messaging`. The seven toolsets are `account`, `calls`, `messaging`, `numbers`, `verification`, `voice_config` and `voice_history`. An unknown name is refused with the list of valid names, the instructions describe only the selected toolsets, and a URL without the parameter offers every tool as before. The README and `TOOLS.md` list the tools of each toolset.

### Changed

- `call_control_update`, `webrtc_tokens_update`, `ten_dlc_brands_update` and `ten_dlc_brand_campaigns_update` are now marked destructive, so they run in two steps: the first call returns a preview with a `confirmation_token`, and the change is applied when the tool is called again with the same arguments and that token.
- `my_numbers_update`, `my_numbers_bulk_update`, `call_control_collect`, `number_validator_get` and `number_validator_create_bulk` are now marked open-world.
- Replies and output schemas of the `sub_accounts_*` and `api_keys_*` tools no longer carry the full API key. They carry `redacted_api_key` and `redacted_value` instead: three dots followed by the last 4 characters of the key. This replaces the earlier masked `****` value.
- The `sub_accounts_create` and `api_keys_create` descriptions say the reply shows only the last 4 characters of the new key.

### Fixed

- The `call_control_create` description now says the preview shown before a call is placed names the `callback_url` that will receive the call's status updates.

## [1.4.1] - 2026-11-18

### Added

- Optional usage analytics through PostHog. When `POSTHOG_API_KEY` is set, every tool call sends one `$mcp_tool_call` event with the tool name, duration, outcome and error category, MCP client, session and server build, linked to the calling Wavix account but not to its email. Argument values, response bodies and error messages are never sent, and no tool's schema changes. Without `POSTHOG_API_KEY` nothing is sent.

### Changed

- `call_recording_get_by_call`, `speech_analytics_file_get` and `ten_dlc_brand_evidence_get` now return a Wavix API failure as an error result instead of a successful one. The result text is unchanged: the same `{error, status_code, body}` JSON.

## [1.4.0] - 2026-11-17

### Added

- Seven WhatsApp tools: `whatsapp_webhooks_create`, `whatsapp_webhooks_list`,
  `whatsapp_webhooks_get`, `whatsapp_webhooks_update`,
  `whatsapp_webhooks_delete` and `whatsapp_webhooks_send_test` manage webhooks
  for WhatsApp events, and `whatsapp_events_list` reads the events without a
  webhook. `whatsapp_webhooks_create` and `whatsapp_webhooks_update` run in two
  steps, like `call_webhooks_create`: a preview first, then the confirmed call.
  A WhatsApp webhook URL that is not `https` is refused before the preview.

### Changed

- `whatsapp_templates_create` runs in two steps: a preview that lists the
  template components, then the confirmed call. The preview of
  `whatsapp_webhooks_update` lists the changed fields.
- The server instructions no longer call the confirmation token single-use: a
  repeated confirmed call within five minutes returns the stored result.

## [1.3.3] - 2026-11-11

### Changed

- `my_numbers_update`, `my_numbers_bulk_update`, `profile_update`, `ten_dlc_subscriptions_create` and `sub_accounts_create` now run in two steps. The first call changes nothing and returns a preview with a `confirmation_token`: old and new values for a number and for the profile, the affected numbers and the new values for the bulk update, and the values to be created for a 10DLC event subscription and a sub-account. The change is applied when the tool is called again with the same arguments and that token. The descriptions of `ten_dlc_subscriptions_create` and `sub_accounts_create` now say so.
- The confirmation preview for `call_control_create` and `voice_campaigns_create` now shows the automated-call disclosure sentence from the tool description, so the person approving the call sees it at the moment of approval.
- The `my_numbers_delete` tool's input schema now states that exactly one of `ids` or `dids` is required.

### Fixed

- Update tools (`PATCH` and `PUT`) now send a field the assistant sets to `null`, so clearing a field that the API allows clearing (for example the SMS callback URL of a phone number) takes effect instead of reporting success with the value unchanged. For a field the API does not allow clearing, the API's own rejection reaches the assistant. Where a tool asks for confirmation, the preview lists a cleared field as `null` and does not list a field that cannot be cleared as emptied.

## [1.3.2] - 2026-11-06

### Security

- Sub-account and API key tools return each API key masked to its last 4 characters, so the full key no longer reaches the assistant or the chat history.

## [1.3.1] - 2026-10-16

### Changed

- `README.md` and `TOOLS.md` no longer state a tool count, total or per group;
  they explain that the tools shown depend on the permissions approved at
  sign-in and the features enabled on the account.
- The server instructions, every tool description and the confirmation preview
  describe what each tool does and when it applies instead of telling the
  assistant what to do. For the tools that run in two steps, the confirmed call
  is meant to follow the user's approval in a message sent after the preview,
  and an approval given in advance is not an approval of that preview; the
  server checks only that the token matches the arguments and has not expired.

### Fixed

- `TOOLS.md` lists exactly the tools the server registers: the generator takes
  the tool set from the built server, so `cdrs_transcription_get`, which the
  spec marks as not exposed, is no longer listed.

## [1.3.0] - 2026-10-14

### Added

- Every tool annotated with `destructiveHint`, plus `call_webhooks_create`,
  `sip_trunks_update` and `sub_accounts_update`, runs in two steps: the first
  call does nothing and returns a preview with a single-use `confirmation_token`
  valid for 5 minutes; the action runs only when the tool is called again with
  the same arguments and that token, after the user has seen the preview and
  approved it in a later message; repeating that confirmed call returns the
  first result instead of acting again. The preview lists the arguments and,
  for tools that act on an existing call, recording, trunk, key, Sender ID,
  10DLC brand, campaign or evidence file, names it; releasing numbers lists the
  numbers, checkout states the total, and SIP trunk and sub-account updates list
  the settings that change.
- `whatsapp_wabas_list` and `whatsapp_wabas_get` tools.

### Changed

- The tools above no longer act on the first call; a client must call them
  again with the `confirmation_token` from the preview.
- The tools above no longer publish an output schema, so a preview returns as a
  normal result.
- Requires `fastmcp>=3.4.8`; `anyio`, `mcp` and `pydantic` are declared dependencies.
- Call tools (`call_control_create`, `voice_campaigns_create`,
  `call_control_audio_play`, `call_control_collect`,
  `call_control_streams_create`) and the server instructions say that the
  Wavix Terms of Service require the customer to disclose an automated or
  AI-handled call at the start of the call.
- `sip_trunks_update` and `sub_accounts_update` say that only the provided
  fields change; omitted fields no longer revert to their defaults.
  `sip_trunks_update` also says that new `allowed_ips` entries are added to the
  list and that trial accounts get the trial limits on every update.
- `cdrs_retranscribe` asks for confirmation like the other destructive tools.
  It can transcribe an already transcribed call again; the new transcription
  replaces the earlier one.
- `whatsapp_senders_get` no longer mentions a messaging limit tier; the
  messaging limit is on the WhatsApp Business Account (`whatsapp_wabas_get`).
- `sub_accounts_create` and `sub_accounts_update` limit `name` to 75 characters.

### Fixed

- A connection signed in with a Wavix account no longer answers every action with
  "Access denied" once its access token expires. The server now replies with an
  OAuth challenge, so the client renews the token or asks the user to sign in
  again. Connections that use a Wavix API key are unchanged.

## [1.2.0] - 2026-10-07

### Added

- `whatsapp_senders_list` and `whatsapp_templates_get` tools.

### Changed

- Server instructions are descriptive text.
- WhatsApp tool descriptions match the current WhatsApp API.

## [1.1.0] - 2026-09-23

### Added

- WhatsApp tools: senders, templates, and send / list / retrieve messages.
- Agent-facing tool descriptions for the full tool surface, served from an
  overlay file (`src/wavix_mcp/tool_descriptions.yaml`) instead of the OpenAPI spec.
- OAuth 2.1 support: the server acts as a protected resource, and tools are
  filtered by the connecting token's scopes.
- `x-mcp` spec metadata consumption for per-tool annotations and tool exclusion.

### Changed

- Account sign-in is presented alongside API-key auth in the README, the agent
  install guide, and the registry listing.
- Tool schemas are normalized for strict MCP client portability.

### Fixed

- API-key clients keep working when OAuth is enabled.
- Binary download tools honor the `Location` header only on 2xx/3xx responses.
- Invoice download and 10DLC evidence upload are excluded from the tool surface.
- The OAuth issuer is advertised without an RFC 8414-breaking trailing slash.

[Unreleased]: https://github.com/Wavix/wavix-mcp-server/compare/v2.0.1...HEAD
[2.0.1]: https://github.com/Wavix/wavix-mcp-server/compare/v2.0.0...v2.0.1
[2.0.0]: https://github.com/Wavix/wavix-mcp-server/compare/v1.4.4...v2.0.0
[1.4.4]: https://github.com/Wavix/wavix-mcp-server/compare/v1.4.3...v1.4.4
[1.4.3]: https://github.com/Wavix/wavix-mcp-server/compare/v1.4.2...v1.4.3
[1.4.2]: https://github.com/Wavix/wavix-mcp-server/compare/v1.4.1...v1.4.2
[1.4.1]: https://github.com/Wavix/wavix-mcp-server/compare/v1.4.0...v1.4.1
[1.4.0]: https://github.com/Wavix/wavix-mcp-server/compare/v1.3.3...v1.4.0
[1.3.3]: https://github.com/Wavix/wavix-mcp-server/compare/v1.3.2...v1.3.3
[1.3.2]: https://github.com/Wavix/wavix-mcp-server/compare/v1.3.1...v1.3.2
[1.3.1]: https://github.com/Wavix/wavix-mcp-server/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/Wavix/wavix-mcp-server/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/Wavix/wavix-mcp-server/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/Wavix/wavix-mcp-server/compare/v1.0.0...v1.1.0
