export interface AdminExamOption {
  key: string
  text: string
}

export interface AdminExamEvent {
  id: number
  type: 'leave' | 'return' | 'reconnect' | string
  at: string
  duration_ms: number | null
  counted: boolean
}

export interface AdminExamItem {
  seq: number
  stem: string
  type: 'single' | 'multiple' | 'judge' | string
  options: AdminExamOption[]
  chosen: string[]
  correct: boolean | null
  answer: string[]
  analysis: string | null
}

export interface AdminExamRelearnItem {
  material_id: number
  title: string
  category: string
  completed: boolean
}

export interface AdminExamListItem {
  id: number
  course_id: number
  course_name: string
  coach_id: number
  coach_name: string
  staff_no: string | null
  phone_masked: string | null
  branch: string
  team: string | null
  round: number
  attempt_no: number
  started_at: string
  deadline_at: string
  submitted_at: string | null
  submit_reason: 'manual' | 'timeout' | 'switch' | string | null
  correct_count: number | null
  total_count: number
  points: number | null
  full_points: number
  score_pct: number | null
  pass_pct: intOrNumber
  passed: boolean | null
  leave_count: number
  voided: boolean
  voided_at: string | null
  voided_by: number | null
  voided_by_name: string | null
  void_reason: string | null
  can_void: boolean
}

type intOrNumber = number

export interface AdminExamListResponse {
  items: AdminExamListItem[]
  total: number
  page: number
  page_size: number
}

export interface AdminExamDetailResponse extends AdminExamListItem {
  reveal_policy: string
  answers_revealed: boolean
  items: AdminExamItem[]
  relearn: AdminExamRelearnItem[]
  events: AdminExamEvent[]
}
