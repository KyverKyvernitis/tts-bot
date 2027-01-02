# Inventário das extensões Python do Osaka

Referência `c8a182559f5fe5c012db4bb0536e289731ae3a21`. Relatório gerado por `generate.py`.

O registro local produziu **20 cogs**, 65 comandos por prefixo com 73 aliases, 17 comandos slash, 5 grupos slash e 42 listeners. Os listeners são contados por método.

Há também 17 controles tratados em mensagens, com 44 grafias. Cada uma passou pelo analisador com `_` e `🎵`.

O [método, os limites e as diferenças de versão](README.md) explicam o que foi exercitado. As rotas sem prova específica continuam pendentes, incluindo todos os comandos de prefixo registrados pelo discord.py. Os dois comandos de mensagem da Utility passam por listeners.

## Cobertura das entradas de mensagem

| Controle | Grafias depois do prefixo | Cobertura desta etapa |
|---|---|---|
| `ping` | `ping` | Rust, inclusive painel |
| `help` | `help` | Ponte, abertura do cartão |
| `cd` | `cd` | Pendente |
| `rcd` | `rcd` | Pendente |
| `importcd` | `importcd` | Pendente |
| `advanced` | `advanced` | Pendente |
| `ttvmp3` | `ttvmp3` | Pendente |
| `clear` | `clear` | Rust, limpeza da fila no replay |
| `leave` | `leave` | Pendente |
| `join` | `join` | Pendente |
| `ttsvoicerequired` | `ttsvoicerequired` | Pendente |
| `ttsignore` | `ttsignore` | Pendente |
| `reset` | `reset` | Pendente |
| `set_lang` | `set lang` | Pendente |
| `panel_user` | `tts`, `panel`, `painel`, `p` | Pendente, só há despacho parcial de p em Rust |
| `panel_server` | `panel_server`, `panel-server`, `panelserver`, `server_panel`, `server-panel`, `serverpanel`, `painel_server`, `painel-server`, `painelserver`, `servidor_panel`, `servidor-panel`, `servidorpanel`, `sp` | Pendente |
| `panel_toggle` | `panel_toggle`, `panel-toggle`, `paneltoggle`, `panel_toggles`, `panel-toggles`, `paneltoggles`, `toggle_panel`, `toggle-panel`, `togglepanel`, `toggles_panel`, `toggles-panel`, `togglespanel`, `tp` | Pendente |

## Comandos, listeners e indícios por extensão

No slash, apenas `/ping` tem painel nativo e `/help` abre pela ponte. Em feedback, só a solicitação de confirmação do botão Resolver atravessa a ponte. O comando `/feedback` e a confirmação definitiva seguem pendentes.

As localizações indicam o caminho e a linha do código Python fixado. O símbolo ∅ indica ausência pelo método descrito.

### 1. `cogs.antibot` · AntibotCog

`cogs/antibot/cog.py:47`. Armadilhas no SettingsDB, sessões e banimentos adiados. BotLocal consulta o bloqueio antes de encaminhar a mensagem.

- **Prefixo e aliases** — `antibot`, `armadilha`, `trap`
- **Slash** — ∅
- **Grupos** — ∅
- **Listeners** — `on_raw_reaction_add → on_raw_reaction_add (cogs/antibot/cog.py:652)`, `on_raw_message_delete → on_raw_message_delete (cogs/antibot/cog.py:685)`, `on_guild_channel_delete → on_guild_channel_delete (cogs/antibot/cog.py:691)`
- **Imports absolutos fora da biblioteca padrão** — `discord`
- **Consultas literais a cogs** — `GamesCog`, `TicketsCog`
- **Construção direta e decoradores de UI** — `Button`, `LayoutView`
- **Chamadas a add_view** — ∅
- **Ciclos de tasks.loop** — ∅
- **Classes de interface**
  - `cogs/antibot/views.py` — `_TrapChannelSelect (ChannelSelect, L74)`, `AntibotPanelView (LayoutView, L105)`
- **Expressões custom_id**
  - `cogs/antibot/views.py` — `f'antibot:channel:{panel.guild_id}:{panel.owner_id}' (L82)`, `f'antibot:activate:{self.guild_id}:{self.owner_id}' (L151)`, `f'antibot:disable:{self.guild_id}:{self.owner_id}' (L157)`
- **Agendamentos**
  - `cogs/antibot/cog.py` — `_render_loop (L398)`, `_finish_ban (L431)`

### 2. `cogs.application_presence_admin` · ApplicationPresenceAdminCog

`cogs/application_presence_admin.py:506`. Painel do proprietário sobre o ApplicationPresenceService do bot. O serviço mantém as opções e a rotação.

- **Prefixo e aliases** — `presenca`, `presence`
- **Slash** — ∅
- **Grupos** — ∅
- **Listeners** — ∅
- **Imports absolutos fora da biblioteca padrão** — `config`, `discord`, `utility`
- **Consultas literais a cogs** — ∅
- **Construção direta e decoradores de UI** — `Button`, `Select`, `TextInput`
- **Chamadas a add_view** — ∅
- **Ciclos de tasks.loop** — ∅
- **Classes de interface**
  - `cogs/application_presence_admin.py` — `_OwnedLayoutView (LayoutView, L146)`, `PresencePanelView (LayoutView, L159)`, `PresenceRemovePickerView (LayoutView, L283)`, `PresenceRemoveConfirmView (LayoutView, L341)`, `PresenceAddModal (Modal, L386)`, `PresenceEditModal (Modal, L423)`
- **Expressões custom_id**
  - `cogs/application_presence_admin.py` — `f'application_presence:main:{self.owner_id}' (L244)`, `f'application_presence:remove_pick:{self.owner_id}' (L310)`, `f'application_presence:remove_back:{self.owner_id}' (L321)`, `f'application_presence:remove_confirm:{self.owner_id}' (L352)`, `f'application_presence:remove_cancel:{self.owner_id}' (L357)`

### 3. `cogs.birthday` · BirthdayCog

`cogs/birthday/cog.py:48`. SettingsDB, datas, fuso, thread e mensagem do calendário por guilda. O ciclo diário e os bloqueios dependem do servidor.

- **Prefixo e aliases** — `birthday`
- **Slash** — ∅
- **Grupos** — ∅
- **Listeners** — `on_message → birthday_thread_message_listener (cogs/birthday/cog.py:561)`, `on_member_remove → on_member_remove (cogs/birthday/cog.py:602)`
- **Imports absolutos fora da biblioteca padrão** — `discord`
- **Consultas literais a cogs** — ∅
- **Construção direta e decoradores de UI** — `CheckboxGroup`, `LayoutView`, `RadioGroup`, `TextInput`
- **Chamadas a add_view** — ∅
- **Ciclos de tasks.loop** — `cogs/birthday/cog.py:624`
- **Classes de interface**
  - `cogs/birthday/ui/admin_view.py` — `BirthdayAdminView (LayoutView, L40)`
  - `cogs/birthday/ui/buttons.py` — `_BackButton (Button, L6)`, `_EntriesPageButton (Button, L17)`
  - `cogs/birthday/ui/modals.py` — `BirthdayMessageModal (Modal, L22)`, `BirthdayTimeModal (Modal, L78)`, `BirthdayPreferencesModal (Modal, L118)`
  - `cogs/birthday/ui/selects.py` — `_AdminMainSelect (Select, L14)`, `_RegisterChannelSelect (ChannelSelect, L43)`, `_AnnounceChannelSelect (ChannelSelect, L76)`, `_TemplateSelect (Select, L110)`, `_TemplateActionSelect (Select, L131)`, `_RestoreConfirmSelect (Select, L162)`, `_UnknownTemplateConfirmSelect (Select, L197)`, `_VariableCategorySelect (Select, L227)`, `_PreferencesActionSelect (Select, L247)`, `_TestActionSelect (Select, L271)`
- **Agendamentos**
  - `cogs/birthday/cog.py` — `_delete_later (L422)`

### 4. `cogs.chatbot` · Chatbot

`cogs/chatbot/cog.py:80`. Coleção de conversas, memória, preferências e aprovações. Sessão HTTP, provedores de IA, voz e supervisor de tarefas.

- **Prefixo e aliases** — ∅
- **Slash** — `/chatbot configurar`, `/chatbot conhecimento`, `/chatbot memoria`, `/chatbotadmin master`, `/chatbotadmin reset_global`, `/imagem`, `/reset`
- **Grupos** — `/chatbot`, `/chatbotadmin`
- **Listeners** — `on_message → on_message (cogs/chatbot/cog.py:2025)`
- **Imports absolutos fora da biblioteca padrão** — `PIL`, `aiohttp`, `cogs`, `discord`, `edge_tts`, `pymongo`, `utility`
- **Consultas literais a cogs** — `Chatbot`, `Music`, `TTSVoice`, `TicketsCog`
- **Construção direta e decoradores de UI** — `Button`, `ChannelSelect`, `RadioGroup`, `RoleSelect`, `TextInput`
- **Chamadas a add_view** — `cogs/chatbot/actions.py:75`
- **Ciclos de tasks.loop** — ∅
- **Classes de interface**
  - `cogs/chatbot/action_views.py` — `_ActionDecisionButton (Button, L184)`, `ActionRequestView (View, L208)`
  - `cogs/chatbot/views.py` — `ChatbotConfigModal (Modal, L53)`, `_OpenModalView (View, L101)`, `EditConfigView (View, L131)`, `ActionConfigModal (Modal, L191)`, `ActionAllowlistModal (Modal, L236)`, `ProviderConfigModal (Modal, L275)`, `AudioReplyConfigModal (Modal, L312)`, `ConfirmView (View, L353)`, `MasterEditModal (Modal, L396)`, `EditMasterView (View, L426)`
- **Expressões custom_id**
  - `cogs/chatbot/action_views.py` — `custom_id (L198)`
  - `cogs/chatbot/views.py` — `custom_id (L36)`, `custom_id (L44)`, `'chatbot_spontaneous_chance' (L68)`, `'chatbot_action_staff_roles' (L204)`, `'chatbot_action_allowed_roles' (L245)`, `'chatbot_text_provider' (L283)`, `'chatbot_audio_reply_chance' (L321)`, `'chatbot_audio_reply_cooldown' (L325)`
- **Agendamentos**
  - `cogs/chatbot/actions.py` — `run (L251)`, `_execute (L382)`, `execute_action (L520)`, `finish (L593)`
  - `cogs/chatbot/cog.py` — `_cooldown_cleanup_loop (L155)`, `retrieve_facts (L1072)`, `retrieve_knowledge (L1072)`, `_process_chat (L2046)`, `load_context (L2134)`, `get (L2139)`
  - `cogs/chatbot/providers.py` — `_fetch_catalog (L1405)`
  - `cogs/chatbot/runtime.py` — `create_task (L203)`
  - `cogs/chatbot/typing.py` — `_heartbeat (L100)`

### 5. `cogs.color_roles` · ColorRolesCog

`cogs/color_roles.py:1122`. Configuração e mensagens públicas no SettingsDB. Recompõe seletores por mensagem, paletas e emojis da aplicação.

- **Prefixo e aliases** — `color` · `coloredit`
- **Slash** — ∅
- **Grupos** — ∅
- **Listeners** — `on_ready → on_ready (cogs/color_roles.py:1196)`, `on_guild_join → on_guild_join (cogs/color_roles.py:1267)`, `on_guild_remove → on_guild_remove (cogs/color_roles.py:1272)`, `on_guild_role_update → on_guild_role_update (cogs/color_roles.py:1276)`
- **Imports absolutos fora da biblioteca padrão** — `PIL`, `cogs`, `discord`, `utility`
- **Consultas literais a cogs** — ∅
- **Construção direta e decoradores de UI** — `TextInput`
- **Chamadas a add_view** — `cogs/color_roles.py:1314`, `cogs/color_roles.py:1989`, `cogs/color_roles.py:2052`
- **Ciclos de tasks.loop** — ∅
- **Classes de interface**
  - `cogs/color_roles.py` — `_ColorContentEditModal (Modal, L377)`, `_ColorTemplatesEditModal (Modal, L417)`, `_ColorSlotEditModal (Modal, L439)`, `_ColorRoleLinkModal (Modal, L466)`, `_ColorPickerSelect (Select, L516)`, `_ColorPublicPanelView (LayoutView, L537)`, `_ConfirmActionView (LayoutView, L548)`, `_EditContentButton (Button, L576)`, `_EditTemplatesButton (Button, L588)`, `_AddMessageButton (Button, L599)`, `_RemoveMessageModal (Modal, L615)`, `_RemoveMessageButton (Button, L641)`, `_MessageSelect (Select, L655)`, `_MoveMessageButton (Button, L679)`, `_ClearMessageButton (Button, L700)`, `_BlockSlotSelect (Select, L724)`, `_BlockRoleSelect (RoleSelect, L740)`, `_AutoRoleButton (Button, L770)`, `_ChangeActiveMessageButton (Button, L791)`, `_ChangeActiveSlotButton (Button, L812)`, `_MoveOptionButton (Button, L837)`, `_AddOptionButton (Button, L875)`, `_RemoveOptionButton (Button, L899)`, `_LinkExistingRoleButton (Button, L935)`, `_EditSlotButton (Button, L949)`, `_SlotPresetButton (Button, L963)`, `_ColorUnifiedEditView (LayoutView, L987)`
- **Expressões custom_id**
  - `cogs/color_roles.py` — `f'color:select:{guild_id}:{block_index}' (L521)`
- **Agendamentos**
  - `cogs/color_roles.py` — `_delete_message_after (L2100)`, `_delete_message_after (L2101)`

### 6. `cogs.dashboard_sync` · DashboardSync

`cogs/dashboard_sync.py:38`. Consulta revisões no SettingsDB e recarrega o cache. Chama dinamicamente BirthdayCog, FormsCog, TicketsCog, ColorRolesCog e TTSVoice.

- **Prefixo e aliases** — ∅
- **Slash** — ∅
- **Grupos** — ∅
- **Listeners** — ∅
- **Imports absolutos fora da biblioteca padrão** — `discord`
- **Consultas literais a cogs** — ∅
- **Construção direta e decoradores de UI** — ∅
- **Chamadas a add_view** — ∅
- **Ciclos de tasks.loop** — `cogs/dashboard_sync.py:70`

### 7. `cogs.feedback` · FeedbackCog

`cogs/feedback/cog.py:49`. Coleções de protocolos e contadores, fórum, threads e mensagens diretas. Restaura os controles de tópicos abertos.

- **Prefixo e aliases** — ∅
- **Slash** — `/feedback`
- **Grupos** — ∅
- **Listeners** — `on_ready → on_ready (cogs/feedback/cog.py:81)`, `on_message → feedback_message_listener (cogs/feedback/cog.py:1098)`
- **Imports absolutos fora da biblioteca padrão** — `discord`, `pymongo`
- **Consultas literais a cogs** — ∅
- **Construção direta e decoradores de UI** — `LayoutView`, `TextInput`
- **Chamadas a add_view** — `cogs/feedback/cog.py:136`, `cogs/feedback/cog.py:553`
- **Ciclos de tasks.loop** — ∅
- **Classes de interface**
  - `cogs/feedback/modals.py` — `FeedbackModal (Modal, L13)`
  - `cogs/feedback/views.py` — `_ReviewButton (Button, L20)`, `_ResolveButton (Button, L36)`, `FeedbackThreadView (LayoutView, L51)`, `_ConfirmResolveButton (Button, L73)`, `_CancelResolveButton (Button, L89)`, `ResolveConfirmationView (LayoutView, L106)`, `_FeedbackRouteSelect (Select, L142)`, `FeedbackRouteView (LayoutView, L184)`
- **Expressões custom_id**
  - `cogs/feedback/modals.py` — `'feedback_modal_category' (L22)`, `'feedback_modal_description' (L37)`
  - `cogs/feedback/views.py` — `f'feedback:review:{self.protocol}' (L28)`, `f'feedback:resolve:{self.protocol}' (L44)`, `f'feedback:confirm_resolve:{view.protocol}' (L80)`, `f'feedback:cancel_resolve:{view.protocol}' (L95)`, `f'feedback:route:{owner_view.owner_id}:{owner_view.source_message_id}' (L168)`

### 8. `cogs.forms` · FormsCog

`cogs/forms/cog.py:98`. Configuração, respostas, revisão e mensagens publicadas. Bloqueios por guilda e restauração de formulários e análises.

- **Prefixo e aliases** — ∅
- **Slash** — ∅
- **Grupos** — ∅
- **Listeners** — `on_ready → on_ready (cogs/forms/cog.py:119)`, `on_message → on_message (cogs/forms/cog.py:354)`
- **Imports absolutos fora da biblioteca padrão** — `discord`, `utility`
- **Consultas literais a cogs** — ∅
- **Construção direta e decoradores de UI** — `Button`, `ChannelSelect`, `CheckboxGroup`, `LayoutView`, `RadioGroup`, `RoleSelect`, `Select`, `TextInput`
- **Chamadas a add_view** — `cogs/forms/cog.py:143`, `cogs/forms/cog.py:193`, `cogs/forms/cog.py:520`, `cogs/forms/cog.py:552`, `cogs/forms/cog.py:1395`
- **Ciclos de tasks.loop** — ∅
- **Gatilhos sem prefixo** — `c`, `form`, `formulario`, `formulário`
- **Classes de interface**
  - `cogs/forms/modals.py` — `FormSubmissionModal (Modal, L190)`, `PanelEditModal (Modal, L228)`, `SubmissionModalEditModal (Modal, L292)`, `FieldEditModal (Modal, L353)`, `ResponseEditModal (Modal, L482)`, `ApprovalEditModal (Modal, L537)`, `AccentColorsModal (Modal, L604)`, `ApprovalOptionsModal (Modal, L674)`
  - `cogs/forms/views.py` — `FormView (LayoutView, L147)`, `ResponseReviewView (LayoutView, L197)`, `FieldManagerView (LayoutView, L303)`, `CustomizationPanelView (LayoutView, L564)`, `SetupView (LayoutView, L672)`
- **Expressões custom_id**
  - `cogs/forms/views.py` — `f'{CID_SUBMIT_PREFIX}:{self.guild_id}' (L168)`, `f'{CID_REVIEW_APPROVE_PREFIX}:{self.guild_id}:{self.applicant_id}' (L272)`, `f'{CID_REVIEW_REJECT_PREFIX}:{self.guild_id}:{self.applicant_id}' (L278)`, `CID_FIELDS_SELECT (L370)`, `CID_FIELDS_ADD_BTN (L380)`, `CID_FIELDS_EDIT_BTN (L387)`, `CID_FIELDS_REMOVE_BTN (L394)`, `CID_FIELDS_MOVE_UP_BTN (L401)`, `CID_FIELDS_MOVE_DOWN_BTN (L408)`, `CID_FIELDS_REMOVE_CONFIRM_BTN (L425)`, `CID_FIELDS_REMOVE_CANCEL_BTN (L431)`, `CID_CUST_PANEL_BTN (L585)`, `CID_CUST_MODAL_BTN (L586)`, `CID_CUST_RESPONSE_BTN (L587)`, `CID_CUST_OPTIONS_BTN (L588)`, `CID_CUST_COLORS_BTN (L589)`, `CID_CUST_APPROVAL_EDIT_BTN (L590)`, `CID_CUST_DELETE_BTN (L591)`, `CID_SETUP_FORM_SELECT (L689)`, `CID_SETUP_RESP_SELECT (L698)`, `CID_SETUP_CONFIRM_BTN (L706)`

### 9. `cogs.games` · GamesCog

`cogs/games/__init__.py:952`. Economia, fichas, partidas e efeitos no banco. Caches de perfil e classificação, recuperação de Buckshot, áudio e sessões.

- **Prefixo e aliases** — `0to1` · `alvo` · `atirar` · `buckshot` · `changefate` · `coinflip` · `corrida` · `daily`, `bonus`, `login` · `dj` · `economia` · `extrato` · `ficha`, `fichas`, `perfil`, `saldo` · `focus` · `forcerob` · `joker` · `mendigar` · `pay` · `pica` · `pinto` · `poker` · `race`, `raça`, `habilidades` · `rank`, `leaderboard` · `reborn`, `re` · `recarga`, `recarrega` · `rola` · `roleta` · `roubar`, `rob` · `truco`
- **Slash** — `/economia`
- **Grupos** — ∅
- **Listeners** — `on_ready → on_ready (cogs/games/__init__.py:1856)`, `on_voice_state_update → on_voice_state_update (cogs/games/__init__.py:1871)`, `on_member_update → on_member_update (cogs/games/__init__.py:1883)`, `on_member_join → on_member_join (cogs/games/__init__.py:1890)`, `on_member_remove → on_member_remove (cogs/games/__init__.py:1895)`, `on_user_update → on_user_update (cogs/games/__init__.py:1900)`, `on_guild_join → on_guild_join (cogs/games/__init__.py:1905)`, `on_guild_remove → on_guild_remove (cogs/games/__init__.py:1909)`, `on_message → on_message (cogs/games/__init__.py:1924)`, `on_raw_reaction_add → on_raw_reaction_add (cogs/games/__init__.py:1934)`, `on_raw_reaction_remove → on_raw_reaction_remove (cogs/games/__init__.py:1941)`
- **Imports absolutos fora da biblioteca padrão** — `PIL`, `cogs`, `config`, `db`, `discord`, `pymongo`, `utility`
- **Consultas literais a cogs** — `TTSVoice`
- **Construção direta e decoradores de UI** — `Button`, `ChannelSelect`, `LayoutView`, `RadioGroup`, `RoleSelect`, `TextInput`, `UserSelect`
- **Chamadas a add_view** — ∅
- **Ciclos de tasks.loop** — ∅
- **Classes de interface**
  - `cogs/games/__init__.py` — `_MendigarRequestView (LayoutView, L54)`, `_RaceRerollConfirmView (LayoutView, L271)`, `_RacePanelView (LayoutView, L372)`, `_RebornConfirmView (LayoutView, L831)`
  - `cogs/games/commands/admin.py` — `_EconomyStaffModal (Modal, L25)`, `_EconomyChannelModal (Modal, L105)`, `_EconomyModeModal (Modal, L174)`, `_EconomyResetModal (Modal, L230)`, `_EconomyPanelView (LayoutView, L277)`
  - `cogs/games/commands/chip_admin.py` — `_AdminUserAdjustModal (Modal, L33)`, `_AdminUserResetModal (Modal, L126)`, `_AdminRaceModal (Modal, L192)`, `_AdminServerResetModal (Modal, L307)`
  - `cogs/games/games/alvo.py` — `_TargetJoinView (View, L27)`, `_TargetJoinView (LayoutView, L567)`, `_TargetLobbyClosedView (LayoutView, L626)`, `_TargetStateView (LayoutView, L637)`
  - `cogs/games/games/buckshot.py` — `_Lobby (LayoutView, L112)`
  - `cogs/games/games/corrida.py` — `_RaceLobbyView (LayoutView, L125)`, `_RaceLobbyClosedView (LayoutView, L179)`, `_RaceImpulseButton (Button, L197)`, `_RaceImpulseEventView (LayoutView, L207)`, `_RaceStateView (LayoutView, L433)`
  - `cogs/games/games/poker.py` — `PokerSelectionView (View, L73)`
  - `cogs/games/games/truco.py` — `TrucoChallengeView (LayoutView, L75)`, `TrucoTableView (LayoutView, L109)`, `TrucoHandView (LayoutView, L149)`
  - `cogs/games/services/base.py` — `_NegativeDebtConfirmView (LayoutView, L60)`, `_ChipRankPageButton (Button, L111)`, `_ChipRankPaginationView (LayoutView, L140)`
- **Expressões custom_id**
  - `cogs/games/commands/admin.py` — `'games_economy_staff_clear' (L44)`, `'games_economy_channel_clear' (L130)`, `'games_economy_input_mode' (L184)`, `'games_economy_reset_confirm' (L237)`
  - `cogs/games/commands/chip_admin.py` — `'games_chip_admin_adjust_user' (L40)`, `'games_chip_admin_adjust_chips' (L47)`, `'games_chip_admin_adjust_bonus' (L53)`, `'games_chip_admin_reset_user' (L133)`, `'games_chip_admin_reset_user_confirm' (L140)`, `'games_chip_admin_race_user' (L200)`, `'games_chip_admin_race_key' (L207)`, `'games_chip_admin_reset_server_confirm' (L313)`
  - `cogs/games/games/buckshot.py` — `f'buckshot:{game.round_id}:join' (L118)`, `f'buckshot:{game.round_id}:start' (L122)`
  - `cogs/games/games/corrida.py` — `f'{self.view_token}:join' (L133)`, `f'{self.view_token}:start' (L135)`, `f'race_impulse:{view.event_token}:{index}' (L199)`
  - `cogs/games/services/base.py` — `f'games:rank:{custom_direction}:{self.source_page}' (L129)`
- **Agendamentos**
  - `cogs/games/games/alvo.py` — `wait (L531)`, `_cleanup_stale_target_session (L692)`, `_run_target_start_countdown (L819)`
  - `cogs/games/games/buckshot.py` — `_play_buckshot_lobby_sfx (L262)`, `wait (L287)`, `_finish_buckshot (L393)`, `_animate_buckshot_shot (L428)`, `_apply_buckshot_voice_effect (L433)`, `_recover_buckshot_rounds (L747)`
  - `cogs/games/games/corrida.py` — `_cleanup_stale_race_session (L494)`, `_retire_race_view_later (L1000)`
  - `cogs/games/games/poker.py` — `_cancel_poker_game (L227)`
  - `cogs/games/services/audio.py` — `_delayed_disconnect (L233)`, `_cleanup (L324)`
  - `cogs/games/services/base.py` — `_achievement_notice_cleanup_loop (L1145)`, `_show_negative_message_gate (L2083)`, `_show_negative_message_gate (L2087)`, `_cleanup (L4902)`
  - `cogs/games/services/chip_profile_cache.py` — `_read_asset (L213)`, `_fetch_global_user (L216)`
  - `cogs/games/services/payments.py` — `_expire_later (L143)`
  - `cogs/games/services/rank_cache.py` — `_warm_token_icons (L165)`, `_watch_week_rollover (L166)`, `_debounced_refresh (L725)`
  - `cogs/games/services/toggles.py` — `_expire_pica_later (L350)`, `_expire_rola_mute_later (L539)`, `_expire_dj_block_later (L701)`, `_expire_pica_later (L758)`, `_expire_pica_later (L765)`, `_expire_rola_mute_later (L789)`, `_expire_dj_block_later (L810)`

### 10. `cogs.musica` · Music

`cogs/musica/modulo.py:24`. AudioRouter, histórico, fila, arquivo e conexões com o worker. O coordenador de arquivo é iniciado pelo setup.

- **Prefixo e aliases** — `back`, `b`, `previous`, `voltar`, `anterior` · `bassboost` · `clearqueue`, `cq`, `limparfila`, `limparqueue`, `clearq` · `history`, `h`, `historico`, `played` · `loop`, `l`, `repeat`, `repetir` · `move`, `mv`, `mover` · `musicarquivo` · `nightcore` · `np`, `now`, `nowplaying`, `tocando` · `pause`, `pausar`, `pa` · `play`, `tocar`, `music`, `musica` · `queue`, `fila`, `q` · `readd`, `ra`, `readicionar`, `historicofila`, `historicoqueue` · `remove`, `rm`, `remover` · `resume`, `retomar`, `continuar`, `r` · `reverb` · `shuffle`, `sh`, `embaralhar` · `skip`, `s`, `pular` · `skipto`, `goto`, `jump`, `jumpto`, `tocarfila` · `stop`, `st`, `pararmusica`, `musicstop` · `voicestatus`, `voice_status`, `vstatus`, `statusvoz`, `canalstatus`, `setvoicestatus` · `volume`, `v`, `vol`
- **Slash** — ∅
- **Grupos** — ∅
- **Listeners** — `on_message → on_message (cogs/musica/modulo.py:164)`, `on_music_voice_channel_status_update_raw → on_music_voice_channel_status_update_raw (cogs/musica/modulo.py:196)`, `on_voice_channel_status_update → on_voice_channel_status_update (cogs/musica/modulo.py:211)`, `on_voice_state_update → on_voice_state_update (cogs/musica/modulo.py:223)`
- **Imports absolutos fora da biblioteca padrão** — `aiohttp`, `cogs`, `curl_cffi`, `discord`, `flask`, `utility`, `wavelink`, `yt_dlp`
- **Consultas literais a cogs** — `Music`
- **Construção direta e decoradores de UI** — `Button`, `TextInput`
- **Chamadas a add_view** — ∅
- **Ciclos de tasks.loop** — ∅
- **Classes de interface**
  - `cogs/musica/interface/componentes.py` — `VolumeModal (Modal, L1406)`, `SeekModal (Modal, L1469)`, `SearchSelect (Select, L1505)`, `SearchResultView (View, L1707)`, `AddSongModal (Modal, L1714)`, `QueueSelect (Select, L2065)`, `JumpQueuePageModal (Modal, L2109)`, `MoveSelectedModal (Modal, L2142)`, `FinishedMusicMessageView (LayoutView, L2207)`, `StaticMusicMessageView (LayoutView, L2217)`, `QueueConfirmView (LayoutView, L2228)`, `QueueView (LayoutView, L2351)`, `VoiceStatusTemplateModal (Modal, L2726)`, `VoiceStatusIdleModal (Modal, L2751)`, `VoiceStatusPreviewView (LayoutView, L2776)`, `VoiceStatusSettingsView (LayoutView, L2794)`, `PlayerOptionsSelect (Select, L2888)`, `MusicPlayerView (LayoutView, L2978)`
- **Expressões custom_id**
  - `cogs/musica/interface/componentes.py` — `'music:queue:select' (L2099)`, `f'music:queue:confirm:{action}' (L2241)`, `f'music:queue:cancel:{action}' (L2243)`, `'music:queue:play' (L2536)`, `'music:queue:move' (L2538)`, `'music:queue:remove' (L2540)`, `'music:queue:previous' (L2545)`, `'music:queue:page' (L2547)`, `'music:queue:next' (L2549)`, `'music:queue:clear' (L2554)`, `'music:options' (L2917)`, `'music:back' (L3094)`, `'music:pause_resume' (L3101)`, `'music:skip' (L3108)`, `'music:stop' (L3115)`, `'music:queue' (L3122)`
- **Agendamentos**
  - `cogs/musica/agente_telefone/coalescencia_resolucao.py` — `_executar (L101)`
  - `cogs/musica/agente_telefone/comandos.py` — `_runner (L421)`
  - `cogs/musica/agente_telefone/monitor.py` — `_runner (L649)`
  - `cogs/musica/agente_telefone/transporte_http.py` — `finish_old (L68)`
  - `cogs/musica/arquivo_coordenador.py` — `_run (L57)`, `_seed_learned (L59)`
  - `cogs/musica/busca/fontes.py` — `produtor (L126)`
  - `cogs/musica/comandos/tocar.py` — `runner (L231)`, `_watch_music_agent_message (L1025)`, `_watch_queued_music_agent_title (L1079)`, `_watch_music_agent_message (L1086)`
  - `cogs/musica/integracoes/bot.py` — `_executar_reconciliacao_inicial (L56)`
  - `cogs/musica/integracoes/status_canal.py` — `_runner (L679)`, `_runner (L759)`
  - `cogs/musica/interface/carregamento.py` — `_start_bounded (L39)`
  - `cogs/musica/interface/tarefas.py` — `create_task (L21)`
  - `cogs/musica/legado/roteador_audio.py` — `_runner (L1780)`, `_cleanup (L1944)`, `_runner (L2084)`, `_runner (L2215)`, `_prefetch (L2417)`, `resolve_stream (L2495)`, `_music_worker_loop (L2509)`, `_runner (L2832)`, `_runner (L3847)`, `_runner (L3916)`, `_runner (L3959)`
  - `cogs/musica/metadados/provedores_api.py` — `executar_provider_resiliente (L187)`
  - `cogs/musica/metadados/resiliencia.py` — `_executar (L130)`
  - `cogs/musica/reproducao/duracao_fila.py` — `scan (L246)`
  - `cogs/musica/reproducao/inicio.py` — `create_task (L37)`, `run (L220)`
  - `cogs/musica/reproducao/playlist_virtual.py` — `runner (L424)`

### 11. `cogs.role_cooldown` · RoleCooldownCog

`cogs/role_cooldown.py:12`. Menção de cargo configurado. Restaura períodos de espera do SettingsDB e mantém temporizadores por guilda.

- **Prefixo e aliases** — ∅
- **Slash** — ∅
- **Grupos** — ∅
- **Listeners** — `on_message → on_message (cogs/role_cooldown.py:122)`
- **Imports absolutos fora da biblioteca padrão** — `config`, `discord`
- **Consultas literais a cogs** — ∅
- **Construção direta e decoradores de UI** — ∅
- **Chamadas a add_view** — ∅
- **Ciclos de tasks.loop** — ∅
- **Agendamentos**
  - `cogs/role_cooldown.py` — `_cooldown_waiter (L57)`, `_cooldown_waiter (L86)`

### 12. `cogs.role_icons` · RoleIconsCog

`cogs/role_icons/cog.py:43`. Vínculos no SettingsDB, ícones originais e renderizados em disco. Cor do membro, bloqueios e atualização adiada.

- **Prefixo e aliases** — `roleicon`
- **Slash** — ∅
- **Grupos** — ∅
- **Listeners** — `on_member_color_changed → _on_member_color_changed (cogs/role_icons/cog.py:362)`, `on_member_update → _on_member_update (cogs/role_icons/cog.py:367)`
- **Imports absolutos fora da biblioteca padrão** — `discord`, `utility`
- **Consultas literais a cogs** — `ColorRolesCog`
- **Construção direta e decoradores de UI** — `LayoutView`
- **Chamadas a add_view** — ∅
- **Ciclos de tasks.loop** — ∅
- **Agendamentos**
  - `cogs/role_icons/cog.py` — `_debounced_member_update (L305)`

### 13. `cogs.say` · SayCog

`cogs/say.py:116`. Webhook temporário, autor, canal, prazo e anexos da sessão em memória. Verifica permissões e remove o webhook.

- **Prefixo e aliases** — ∅
- **Slash** — `/say`
- **Grupos** — ∅
- **Listeners** — `on_message → _say_on_message (cogs/say.py:412)`
- **Imports absolutos fora da biblioteca padrão** — `discord`
- **Consultas literais a cogs** — ∅
- **Construção direta e decoradores de UI** — `TextInput`, `UserSelect`
- **Chamadas a add_view** — ∅
- **Ciclos de tasks.loop** — ∅
- **Classes de interface**
  - `cogs/say.py` — `_SayModal (Modal, L42)`
- **Expressões custom_id**
  - `cogs/say.py` — `'say_user' (L64)`, `'say_text' (L72)`, `'say_30s' (L79)`
- **Agendamentos**
  - `cogs/say.py` — `_delete_webhook_quietly (L127)`, `_expire_session_later (L320)`

### 14. `cogs.self_roles` · SelfRoles

`cogs/self_roles/cog.py:22`. SettingsDB separa rascunhos de publicações. Bloqueio por membro e guilda, restauração dos cartões por ID da mensagem e atualização dos posts publicados.

- **Prefixo e aliases** — `cargos`
- **Slash** — ∅
- **Grupos** — ∅
- **Listeners** — `on_ready → on_ready (cogs/self_roles/cog.py:49)`
- **Imports absolutos fora da biblioteca padrão** — `discord`, `utility`
- **Consultas literais a cogs** — ∅
- **Construção direta e decoradores de UI** — `TextInput`
- **Chamadas a add_view** — `cogs/self_roles/cog.py:43`
- **Ciclos de tasks.loop** — ∅
- **Classes de interface**
  - `cogs/self_roles/editor.py` — `PanelModal (Modal, L34)`, `Confirm (LayoutView, L76)`, `Editor (LayoutView, L156)`
  - `cogs/self_roles/public.py` — `RoleMenu (Select, L42)`, `RoleCard (LayoutView, L118)`
- **Expressões custom_id**
  - `cogs/self_roles/public.py` — `menu_id(guild_id, post) (L52)`

### 15. `cogs.terminal_cmd` · TerminalCommandCog

`cogs/terminal_cmd.py:411`. Execução privilegiada, arquivos e subprocessos. Também mantém anúncios e sincronização com recuperação de operações em SQLite.

- **Prefixo e aliases** — `cmd`
- **Slash** — ∅
- **Grupos** — ∅
- **Listeners** — ∅
- **Imports absolutos fora da biblioteca padrão** — `aiohttp`, `config`, `discord`
- **Consultas literais a cogs** — `SelfRoles`
- **Construção direta e decoradores de UI** — `LayoutView`, `TextInput`
- **Chamadas a add_view** — ∅
- **Ciclos de tasks.loop** — ∅
- **Subcomandos internos de cmd e aliases** — `help` · `dm` · `canal`, `channel` · `nano`, `vim`, `vi`, `micro`, `edit` · `anunciar` · `julgamento` · `oraculo` · `sorte` · `batalha` · `escolher` · `moeda` · `titulo` · `raridade` · `boleto` · `cafe` · `link` · `push` · `perms` · `unlink` · `syncroles`
- **Classes de interface**
  - `cogs/terminal_cmd.py` — `_TerminalNoticeView (LayoutView, L202)`, `_EditorEditModal (Modal, L210)`, `_EditorButton (Button, L264)`, `_TerminalEditorView (LayoutView, L274)`
  - `cogs/terminal_fun/__init__.py` — `TerminalCardView (LayoutView, L566)`, `_HelpButton (Button, L598)`, `TerminalHelpView (LayoutView, L612)`
  - `cogs/terminal_fun/discord_anuncios.py` — `_BotaoAnuncio (Button, L37)`, `_TextoAnuncio (Modal, L46)`, `_AbrirAnuncio (LayoutView, L62)`, `_PainelAnuncio (LayoutView, L113)`
  - `cogs/terminal_fun/sincronizacao/acompanhamento.py` — `Controle (LayoutView, L20)`
  - `cogs/terminal_fun/sincronizacao/painel.py` — `Botao (Button, L23)`, `Menu (Select, L32)`, `Vista (LayoutView, L41)`, `Abertura (LayoutView, L87)`, `Painel (LayoutView, L146)`
  - `cogs/terminal_fun/sincronizacao/painel_perms.py` — `ControlePermissoes (LayoutView, L233)`
- **Agendamentos**
  - `cogs/terminal_cmd.py` — `collect (L879)`, `collect (L880)`
  - `cogs/terminal_fun/discord_anuncios.py` — `_processar (L174)`
  - `cogs/terminal_fun/sincronizacao/__init__.py` — `_retomar (L40)`
  - `cogs/terminal_fun/sincronizacao/acompanhamento.py` — `_publicar (L139)`
  - `cogs/terminal_fun/sincronizacao/aplicacao.py` — `_requisitar (L1010)`, `_requisitar (L1051)`, `wait (L1134)`

### 16. `cogs.tickets` · TicketsCog

`cogs/tickets/cog.py:52`. Configuração e canais no SettingsDB. Restaura painel público e ações de cada ticket pelas mensagens gravadas.

- **Prefixo e aliases** — `ticket` · `ticketedit`
- **Slash** — ∅
- **Grupos** — ∅
- **Listeners** — `on_ready → on_ready (cogs/tickets/cog.py:68)`
- **Imports absolutos fora da biblioteca padrão** — `discord`
- **Consultas literais a cogs** — ∅
- **Construção direta e decoradores de UI** — `Button`, `LayoutView`, `Select`, `TextInput`, `UserSelect`
- **Chamadas a add_view** — `cogs/tickets/cog.py:81`, `cogs/tickets/cog.py:95`, `cogs/tickets/cog.py:202`, `cogs/tickets/cog.py:228`, `cogs/tickets/cog.py:500`
- **Ciclos de tasks.loop** — ∅
- **Classes de interface**
  - `cogs/tickets/modals.py` — `SuggestionModal (Modal, L174)`, `OtherTicketModal (Modal, L192)`, `ReportTicketModal (Modal, L210)`, `PanelEditModal (Modal, L299)`, `AppearanceEditModal (Modal, L325)`, `OptionsEditModal (Modal, L373)`, `ChannelsEditModal (Modal, L463)`, `RolesEditModal (Modal, L529)`, `PermissionsEditModal (Modal, L605)`, `ReportTypesEditModal (Modal, L671)`, `TextsEditModal (Modal, L689)`, `TicketOptionEditModal (Modal, L773)`, `SingleTicketTextModal (Modal, L895)`, `GenericTicketModal (Modal, L964)`, `GenericChannelModal (Modal, L1000)`
  - `cogs/tickets/views.py` — `TicketPublicPanelView (LayoutView, L157)`, `PartnershipConfirmView (LayoutView, L222)`, `SimpleNoticeView (LayoutView, L260)`, `TicketChannelView (LayoutView, L266)`, `AddUserView (LayoutView, L329)`, `CloseConfirmView (LayoutView, L363)`, `SuggestionMessageView (LayoutView, L407)`, `TicketEditorView (LayoutView, L420)`, `TicketPanelOptionsEditorView (LayoutView, L671)`, `TicketOptionDeleteConfirmView (LayoutView, L815)`, `TicketTextsEditorView (LayoutView, L884)`, `TicketOptionTextsEditorView (LayoutView, L945)`, `TicketPermissionsEditorView (LayoutView, L1009)`
- **Expressões custom_id**
  - `cogs/tickets/modals.py` — `f'tickets:report_type:{self.guild_id}' (L242)`, `f'tickets:report_user:{self.guild_id}' (L267)`, `f'tickets:options_enabled:{self.guild_id}' (L395)`, `f'tickets:options_multiple:{self.guild_id}' (L402)`, `f'tickets:options_transcript:{self.guild_id}' (L406)`, `f'tickets:options_webhook:{self.guild_id}' (L410)`, `f'tickets:channels_category:{self.guild_id}' (L482)`, `f'tickets:channels_logs:{self.guild_id}' (L491)`, `f'tickets:channels_suggestions:{self.guild_id}' (L500)`, `f'tickets:roles_staff:{self.guild_id}' (L547)`, `f'tickets:roles_partnership:{self.guild_id}' (L555)`, `f'tickets:roles_report:{self.guild_id}' (L563)`, `f'tickets:roles_other:{self.guild_id}' (L571)`, `f'tickets:permissions:{self.guild_id}:{self.scope}' (L625)`, `f'tickets:option_flow:{self.guild_id}:{self.option_id}' (L810)`, `f'tickets:option_target_channel:{self.guild_id}:{self.option_id}' (L820)`
  - `cogs/tickets/views.py` — `f'tickets:panel:{self.guild_id}' (L192)`, `f'tickets:confirm_ticket:{self.guild_id}:{self.user_id}:{self.option_id}' (L235)`, `f'tickets:close:{self.guild_id}:{self.channel_id}' (L277)`, `f'tickets:add_user_select:{self.guild_id}:{self.channel_id}:{self.staff_id}' (L340)`, `f'tickets:close_confirm:{self.guild_id}:{self.channel_id}:{self.user_id}' (L374)`, `f'tickets:close_cancel:{self.guild_id}:{self.channel_id}:{self.user_id}' (L380)`, `f'tickets:editor_select:{guild_id}:{staff_id}' (L525)`, `f'tickets:edit_preview:{guild_id}:{staff_id}' (L533)`, `f'tickets:edit_delete:{guild_id}:{staff_id}' (L538)`, `f'tickets:panel_options_select:{self.guild_id}:{self.staff_id}' (L712)`, `f'tickets:panel_option_edit:{self.guild_id}:{self.staff_id}' (L720)`, `f'tickets:panel_option_add:{self.guild_id}:{self.staff_id}' (L726)`, `f'tickets:panel_option_delete:{self.guild_id}:{self.staff_id}' (L731)`, `f'tickets:option_delete_confirm:{self.guild_id}:{self.staff_id}' (L823)`, `f'tickets:option_delete_back:{self.guild_id}:{self.staff_id}' (L824)`, `f'tickets:texts_select:{self.guild_id}:{self.staff_id}' (L913)`, `f'tickets:option_texts:{self.guild_id}:{self.staff_id}:{self.option_id}' (L984)`, `f'tickets:permissions_select:{self.guild_id}:{self.staff_id}' (L1047)`
- **Agendamentos**
  - `cogs/tickets/cog.py` — `_delete_message_after (L685)`, `_delete_message_after (L686)`

### 17. `cogs.utility` · Utility

`cogs/utility.py:27`. Caches de prefixos, permissões e IDs, cartões com prazo e atividade recente. Também há painel de status, workers e configuração de endpoints.

- **Prefixo e aliases** — `base` (oculto) · `status` (oculto) · `workers`, `worker`, `w` (oculto)
- **Slash** — `/help`, `/ping`, `/ttsendpoint (guilda)`
- **Grupos** — ∅
- **Listeners** — `on_message → on_ping_message (utility/commands/ping.py:404)`, `on_interaction → on_interaction (utility/commands/help.py:93)`, `on_message → on_message (utility/commands/help.py:161)`
- **Imports absolutos fora da biblioteca padrão** — `cogs`, `config`, `discord`, `psutil`, `utility`
- **Consultas literais a cogs** — `GamesCog`, `Music`, `TicketsCog`
- **Construção direta e decoradores de UI** — `Button`, `CheckboxGroup`, `LayoutView`, `Select`, `TextInput`
- **Chamadas a add_view** — ∅
- **Ciclos de tasks.loop** — ∅
- **Classes de interface**
  - `utility/commands/ping.py` — `PingLoadingView (LayoutView, L173)`, `PingPanelView (LayoutView, L184)`
  - `utility/commands/ttsendpoint.py` — `EdgeEndpointModal (Modal, L15)`
  - `utility/commands/workers.py` — `WorkerRolesEditorView (LayoutView, L1563)`, `LastJobResultView (LayoutView, L1727)`, `WorkersPanelView (LayoutView, L1770)`, `PairWorkerModal (Modal, L2483)`, `RenameWorkerModal (Modal, L2724)`
  - `utility/help_center.py` — `HelpCenterView (LayoutView, L703)`
  - `utility/status/views.py` — `_StatusButton (Button, L21)`, `_TTSSectionSelect (Select, L34)`, `StatusView (LayoutView, L50)`
- **Expressões custom_id**
  - `utility/help_center.py` — `f'{control_prefix}:area' (L777)`, `f'{control_prefix}:close' (L781)`, `f'{control_prefix}:home' (L784)`
- **Agendamentos**
  - `utility/commands/base.py` — `get_archive (L41)`
  - `utility/commands/help.py` — `_expire_at_deadline (L35)`
  - `utility/commands/status.py` — `close (L51)`
  - `utility/commands/workers.py` — `_core_worker_auto_wake_loop (L3277)`

### 18. `cogs.welcome` · WelcomeCog

`cogs/welcome/cog.py:43`. Configuração por guilda, convites, regras e variantes para canal, DM e webhook. Caches de cores e tarefas de convites e limpeza de emojis.

- **Prefixo e aliases** — `welcome`, `boasvindas`, `boas-vindas`, `boas`, `bv`
- **Slash** — ∅
- **Grupos** — ∅
- **Listeners** — `on_member_join → on_member_join (cogs/welcome/cog.py:333)`, `on_member_remove → on_member_remove (cogs/welcome/cog.py:376)`
- **Imports absolutos fora da biblioteca padrão** — `PIL`, `config`, `discord`
- **Consultas literais a cogs** — ∅
- **Construção direta e decoradores de UI** — `CheckboxGroup`, `LayoutView`, `RadioGroup`, `Select`, `TextInput`
- **Chamadas a add_view** — ∅
- **Ciclos de tasks.loop** — ∅
- **Classes de interface**
  - `cogs/welcome/ui/buttons.py` — `_ToggleButton (Button, L15)`, `_ChannelButton (Button, L36)`, `_EditTextButton (Button, L48)`, `_BackButton (Button, L58)`, `_CloseButton (Button, L69)`, `_PreviewButton (Button, L87)`
  - `cogs/welcome/ui/modals_message.py` — `WelcomeModeModal (Modal, L33)`, `WelcomeMessageModal (Modal, L71)`, `WelcomeEmbedContentModal (Modal, L105)`, `WelcomeEmbedTextModal (Modal, L130)`, `WelcomeEmbedAuthorModal (Modal, L176)`, `WelcomeEmbedImagesModal (Modal, L224)`, `WelcomeEmbedFooterModal (Modal, L281)`
  - `cogs/welcome/ui/modals_misc.py` — `WelcomeDmModal (Modal, L36)`, `WelcomeDmOptionsModal (Modal, L79)`, `WelcomeVisualModal (Modal, L108)`, `WelcomeDecorativeEmojiModal (Modal, L195)`, `WelcomeWebhookSetupModal (Modal, L226)`, `WelcomeWebhookAppearanceModal (Modal, L291)`, `WelcomeWebhookModal (Modal, L370)`, `WelcomeQuickOptionsModal (Modal, L374)`
  - `cogs/welcome/ui/modals_special.py` — `SpecialRuleCreateModal (Modal, L36)`, `SpecialInviteRuleModal (Modal, L102)`, `SpecialRuleTextModal (Modal, L131)`, `SpecialRuleVisualModal (Modal, L160)`, `SpecialRuleWebhookModal (Modal, L214)`
  - `cogs/welcome/ui/modals_variants.py` — `WelcomeVariantCreateModal (Modal, L33)`, `WelcomeVariantSettingsModal (Modal, L75)`, `WelcomeVariantContentModal (Modal, L109)`, `WelcomeVariantVisualModal (Modal, L154)`
  - `cogs/welcome/ui/panels.py` — `WelcomeAdminView (LayoutView, L72)`
  - `cogs/welcome/ui/selects.py` — `_MainSelect (Select, L48)`, `_MessageActionSelect (Select, L68)`, `_PresetSelect (Select, L114)`, `_RenderModeSelect (Select, L154)`, `_ModeActionSelect (Select, L172)`, `_ChannelSelect (ChannelSelect, L184)`, `_ChannelActionSelect (Select, L218)`, `_WebhookNameModeSelect (Select, L238)`, `_WebhookActionSelect (Select, L259)`, `_WebhookExistingSelect (Select, L291)`, `_DmActionSelect (Select, L327)`, `_DmRenderModeSelect (Select, L360)`, `_RoleSelect (RoleSelect, L379)`, `_RoleActionSelect (Select, L403)`, `_VisualStyleSelect (Select, L421)`, `_VisualActionSelect (Select, L438)`, `_SpecialMainSelect (Select, L472)`, `_SpecialRuleListSelect (Select, L505)`, `_SpecialInviterSelect (UserSelect, L523)`, `_SpecialInviteChannelSelect (ChannelSelect, L552)`, `_SpecialRuleActionSelect (Select, L582)`, `_SpecialRuleModeSelect (Select, L651)`, `_SpecialRuleChannelSelect (ChannelSelect, L667)`, `_SpecialRuleChannelActionSelect (Select, L687)`, `_SpecialRuleRoleSelect (RoleSelect, L699)`, `_LeaveSelect (Select, L717)`, `_VariantListSelect (Select, L733)`, `_VariantActionSelect (Select, L765)`, `_VariantEditActionSelect (Select, L785)`
- **Agendamentos**
  - `cogs/welcome/cog.py` — `_warmup_invites (L150)`, `_emoji_midnight_purge_loop (L151)`
  - `cogs/welcome/ui/buttons.py` — `_refresh_invite_cache_for_guild (L31)`

### 19. `cogs.tts.cog` · TTSVoice

`cogs/tts/cog.py:179`. SettingsDB, perfis, prefixos, sessões e filas de voz. Deduplicação, cache de vozes, catálogo de CDs, recuperação e telemetria.

- **Prefixo e aliases** — `testdm` (oculto)
- **Slash** — `/tts menu`, `/tts server menu`, `/tts status`
- **Grupos** — `/tts`, `/tts server`, `/tts voices`
- **Listeners** — `on_message → on_message (cogs/tts/cog.py:3578)`, `on_voice_state_update → on_voice_state_update (cogs/tts/cog.py:3768)`
- **Imports absolutos fora da biblioteca padrão** — `PIL`, `aiohttp`, `cogs`, `config`, `discord`, `edge_tts`, `gtts`, `osaka_cd`, `requests`, `utility`
- **Consultas literais a cogs** — `Music`
- **Construção direta e decoradores de UI** — `Button`, `LayoutView`, `RadioGroup`, `Select`, `TextInput`, `button`
- **Chamadas a add_view** — ∅
- **Ciclos de tasks.loop** — ∅
- **Classes de interface**
  - `cogs/tts/interface/controles_paineis.py` — `BotaoLancadorPublicoTTS (Button, L20)`, `SeletorAlvoPrefixo (Select, L34)`, `SeletorPainelPrincipalTTS (Select, L79)`, `SeletorAcaoModoTTS (Select, L148)`
  - `cogs/tts/interface/editar_cd.py` — `_EditorView (LayoutView, L74)`, `_EditModal (Modal, L271)`
  - `cogs/tts/interface/importar_cd.py` — `_DetailsModal (Modal, L261)`, `_DetailsView (LayoutView, L304)`, `_ChoicesView (LayoutView, L349)`
  - `cogs/tts/interface/modais_atts.py` — `ModalConfiguracaoATTS (Modal, L212)`
  - `cogs/tts/interface/modais_servidor.py` — `ModalPrefixosServidor (Modal, L24)`, `ModalRegrasServidorTTS (Modal, L93)`
  - `cogs/tts/interface/modais_simples.py` — `ModalCodigoIdioma (Modal, L14)`, `VisaoAjudaIdioma (View, L42)`, `ModalPrefixoBot (Modal, L113)`, `ModalPrefixoATTS (Modal, L138)`, `ModalPrefixoTeto (Modal, L163)`, `ModalPrefixoGTTS (Modal, L188)`, `ModalPrefixoEdge (Modal, L213)`, `SeletorCargoIgnorado (RoleSelect, L238)`, `ModalApelidoFalado (Modal, L263)`
  - `cogs/tts/interface/modais_vozes_online.py` — `ModalConfiguracaoEdge (Modal, L32)`, `ModalConfiguracaoGTTS (Modal, L258)`, `ModalConfiguracaoTeto (Modal, L378)`
  - `cogs/tts/interface/modal_piper.py` — `ModalConfiguracaoPiper (Modal, L27)`
  - `cogs/tts/interface/seletores_basicos.py` — `SeletorModo (Select, L14)`, `SeletorIdioma (Select, L42)`, `SeletorVelocidade (Select, L74)`, `SeletorTom (Select, L103)`, `SeletorRegiaoVoz (Select, L132)`, `SeletorVoz (Select, L179)`, `SeletorToggle (Select, L205)`
  - `cogs/tts/interface/ttv_acoes.py` — `VisaoConfirmacaoTTV (View, L112)`
  - `cogs/tts/interface/visao_efeitos_avancados.py` — `ModalEfeitosAvancadosTTS (Modal, L72)`
  - `cogs/tts/interface/visoes_base.py` — `VisaoBaseTTS (View, L49)`, `VisaoSelecaoSimples (View, L127)`
- **Expressões custom_id**
  - `cogs/tts/interface/componentes.py` — `attr_name (L85)`, `attr_name (L108)`, `custom_id (L211)`, `custom_id (L245)`, `custom_id (L286)`, `custom_id (L314)`
  - `cogs/tts/interface/editar_cd.py` — `'cd-editor:select' (L100)`, `'cd-editor:edit' (L112)`, `'cd-editor:close' (L114)`, `'cd-editor:previous' (L118)`, `'cd-editor:next' (L120)`, `'cd-editor:name' (L277)`, `'cd-editor:artist' (L279)`, `'cd-editor:video' (L281)`
  - `cogs/tts/interface/importar_cd.py` — `'cd-import:details' (L314)`, `'cd-import:cancel' (L316)`, `'cd-import:choice' (L372)`, `'cd-import:retry' (L379)`, `'cd-import:cancel' (L381)`
  - `cogs/tts/interface/painel_canto.py` — `'ttv:cd:melody' (L407)`, `'ttv:cd:previous' (L424)`, `'ttv:cd:next' (L427)`, `'ttv:cd:preview' (L433)`, `'ttv:cd:apply' (L440)`
  - `cogs/tts/interface/ttv_acoes.py` — `'ttv:preview' (L122)`, `'ttv:reset' (L123)`
  - `cogs/tts/interface/visao_efeitos_avancados.py` — `f'tts_advanced_{effect}' (L58)`, `f'tts:advanced:edit:{self.guild_id}:{self.owner_id}' (L156)`, `f'tts:advanced:reset:{self.guild_id}:{self.owner_id}' (L163)`
- **Agendamentos**
  - `cogs/tts/arrangement_audio.py` — `to_thread (L268)`, `to_thread (L349)`
  - `cogs/tts/audio.py` — `_resolve_or_generate_singleflight_audio (L820)`, `_worker_loop (L944)`, `send_notice (L1514)`, `_edge_stream_pipe_writer (L2021)`, `retire (L2192)`, `close (L2199)`, `close_after_cancellation (L2214)`, `_tts_agent_health_loop (L2978)`, `_runner (L3461)`, `create_task (L3526)`, `_flush_persistent_synt_successes (L3568)`, `_runner (L3619)`, `to_thread (L4217)`, `_worker_voice_agent_register_session (L5270)`, `_worker_voice_agent_register_handoff (L5274)`, `_worker_voice_agent_prepare_transfer (L5278)`, `_worker_voice_agent_probe_connection (L5324)`, `_worker_voice_agent_clear_session (L5399)`, `_worker_voice_agent_clear_handoff (L5402)`, `prepare (L6041)`, `_store_worker_turbo_cache_limited (L6248)`, `_tts_benchmark_local_engine (L6738)`, `_tts_benchmark_worker_engine (L6739)`, `_send_tts_turbo_benchmark_report (L6808)`, `runner (L6874)`, `to_thread (L7805)`, `_resolve_audio_path (L8648)`, `_resolve_audio_path (L8664)`, `_ensure_connected_fast (L8860)`, `_resolve_audio_path (L8863)`, `_resolve_and_prime_audio (L8869)`, `_wait_and_prefetch_next (L8879)`
  - `cogs/tts/cd_audio.py` — `to_thread (L186)`, `produce (L213)`, `_finalize_cd_pcm_stream (L255)`
  - `cogs/tts/cog.py` — `_load_edge_voices (L232)`, `refresh_bundled_cd_artwork (L238)`, `refresh_imported_cd_artwork (L240)`, `_boot_warmup (L242)`, `_restore_voice_sessions_after_ready (L244)`, `_runner (L1512)`, `_worker (L1551)`, `_runner (L1709)`, `refresh (L2106)`, `_runner (L2298)`, `_complete_safely (L3442)`, `_process_tts_message (L3600)`
  - `cogs/tts/engines_rust.py` — `to_thread (L22)`, `to_thread (L65)`, `to_thread (L81)`
  - `cogs/tts/interface/application_emojis.py` — `_synchronize (L188)`
  - `cogs/tts/interface/importar_cd.py` — `_animate_progress (L115)`
  - `cogs/tts/interface/painel_canto.py` — `_watch_catalog (L110)`
  - `cogs/tts/prepared.py` — `to_thread (L188)`, `to_thread (L200)`
  - `cogs/tts/providers_rust.py` — `pump_chunk (L47)`
  - `cogs/tts/render_rust.py` — `to_thread (L51)`
  - `cogs/tts/replay_rust.py` — `to_thread (L64)`, `_notify (L142)`
  - `cogs/tts/runtime.py` — `to_thread (L168)`
  - `cogs/tts/streaming.py` — `_produce_shared_job (L187)`, `acquire (L270)`, `wait (L271)`, `_materialize_shared_job (L320)`, `_materialize_shared_job (L506)`, `_materialize_shared_job (L579)`, `_shared_stream_reader (L675)`, `to_thread (L686)`

### 20. `cogs.tts.toggle` · TTSToggle

`cogs/tts/toggle.py:27`. Entrada delegada a TTSVoice. Usa a guilda, permissões e o estado do painel de opções da outra extensão.

- **Prefixo e aliases** — ∅
- **Slash** — `/toggle_menu`
- **Grupos** — ∅
- **Listeners** — ∅
- **Imports absolutos fora da biblioteca padrão** — `config`, `discord`
- **Consultas literais a cogs** — `TTSVoice`
- **Construção direta e decoradores de UI** — ∅
- **Chamadas a add_view** — ∅
- **Ciclos de tasks.loop** — ∅
