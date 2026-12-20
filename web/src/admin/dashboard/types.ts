export interface CourseOption {
  id: number
  name: string
}

export interface BranchDashboardRow {
  branch: string
  coach_count: number
  learning_rate: number
  pass_rate: number
  relearning_count: number
  active_7d: number
}

export interface TeamDashboardRow {
  branch: string
  team: string | null
  coach_count: number
  learning_rate: number
  pass_rate: number
  relearning_count: number
  active_7d: number
}

export interface DashboardResponse {
  coach_count: number
  learning_rate: number
  pass_rate: number
  relearning_count: number
  active_7d: number
  scope: string
  course_id: number | null
  course_name: string | null
  updated_at: string
  by_branch: BranchDashboardRow[]
  by_team: TeamDashboardRow[]
}

export type UnqualifiedStage = 'learning' | 'exam_ready' | 'in_exam' | 'relearning'

export interface UnqualifiedCoachItem {
  coach_id: number
  name: string
  phone_masked: string | null
  branch: string
  team: string | null
  stage: UnqualifiedStage | string
  best_pct: number | null
  attempts: number
}

export interface UnqualifiedListResponse {
  items: UnqualifiedCoachItem[]
  total: number
  page: number
  page_size: number
}
