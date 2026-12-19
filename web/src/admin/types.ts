export type AdminRole = 'admin' | 'branch_head' | 'team_lead'

export interface AdminUserSummary {
  id: number
  display_name: string
  role: AdminRole
  scope_branch: string | null
  scope_team: string | null
}

export interface AdminLoginResponse {
  user: AdminUserSummary
  must_change_password: boolean
}

export interface AdminMeResponse {
  user: AdminUserSummary
  must_change_password: boolean
}

export interface PaginatedResponse<T> {
  items: T[]
  total: number
  page: number
  page_size: number
}

export type CoachStatus = 'active' | 'leave' | 'disabled'
export type CoachBoard = 'snowboard' | 'ski' | 'both'
export type CoachLoginState = 'ok' | 'no_phone' | 'disabled' | 'no_pin'

export interface CoachRecord {
  id: number
  staff_no: string | null
  name: string
  phone_masked: string | null
  branch: string | null
  team: string | null
  board_raw: string | null
  board: CoachBoard | null
  grade: string | null
  duty: string | null
  status: CoachStatus
  login_state: CoachLoginState
  pin_must_change: boolean
  created_at: string
  updated_at: string
}

export interface RosterReportIssue {
  row: number
  code: string
  message: string
}

export interface RosterReportSummary {
  importable: number
  blocking_count?: number
  warning_count?: number
  NO_PHONE?: number
  TEST_ROW?: number
  BOARD_UNKNOWN?: number
  will_disable_on_replace?: number
  will_disable_on_replace_include_test?: number
  [key: string]: number | undefined
}

export interface RosterImportReport {
  total: number
  blocking: RosterReportIssue[]
  warnings: RosterReportIssue[]
  summary: RosterReportSummary
  will_disable_on_replace?: number
  board_values: Record<string, number>
}

export interface RosterPreviewResponse {
  id: string
  report: RosterImportReport
}

export interface ImportCommitResult {
  created: number
  updated: number
  disabled: number
  skipped: number
}

export type CourseRelearnMode = 'linked' | 'full'
export type CourseRevealPolicy = 'after_pass' | 'on_fail'
export type CourseTargetBoard = 'snowboard' | 'ski'

export interface CourseTargetRecord {
  id?: number
  branch: string | null
  team: string | null
  board: CourseTargetBoard | null
}

export interface CourseRecord {
  id: number
  name: string
  sort: number
  pass_pct: number | null
  draw_count: number | null
  duration_min: number | null
  relearn_mode: CourseRelearnMode
  reveal_policy: CourseRevealPolicy
  published: boolean
  published_at: string | null
  created_at: string
  updated_at: string
  active_question_count: number
  effective_pass_pct: number | null
  publish_blockers: string[]
  warnings: string[]
  targets: CourseTargetRecord[]
  matched_coach_count: number
}

export interface CourseTargetsResponse {
  targets: CourseTargetRecord[]
  matched_coach_count: number
}

export interface CourseCategoryRecord {
  id: number
  course_id: number
  name: string
  sort: number
  active: boolean
  material_count: number
  question_count: number
  created_at: string
}

export interface CourseMaterialBrief {
  id: number
  course_id: number
  category_id: number
  category_name?: string | null
  title: string
  type: 'video' | 'doc'
  status: string
  duration_sec: number | null
  sort: number
}

export interface CourseQuestionBrief {
  id: number
  course_id: number
  category_id: number
  category_name?: string | null
  type: 'single' | 'multiple' | 'judge'
  stem: string
  status: string
  note: string | null
}

export interface AdminUserRecord {
  id: number
  username: string
  display_name: string
  role: AdminRole
  scope_branch: string | null
  scope_team: string | null
  active: boolean
  must_change_password: boolean
  created_at: string
  updated_at: string
  initial_password?: string
}

export interface AdminSettingsResponse {
  default_pass_pct: number | null
}

export interface AuditLogRecord {
  id: number
  actor_type: 'admin' | 'coach' | 'system' | string
  actor_id: number | null
  actor_name: string | null
  action: string
  target_type: string | null
  target_id: string | number | null
  detail: Record<string, unknown> | null
  ip: string | null
  at: string
}
