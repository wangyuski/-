export type CourseStage = 'learning' | 'exam_ready' | 'in_exam' | 'relearning'
export type MaterialType = 'video' | 'doc'
export type SubmitReason = 'manual' | 'timeout' | 'switch'

export interface CoachSummary {
  id: number
  name: string
  branch: string | null
  team: string | null
}

export interface CoachLoginResponse {
  coach: CoachSummary
  must_change_pin: boolean
}

export interface CoachMeResponse {
  coach: CoachSummary
  must_change_pin: boolean
  open_exam_id: number | null
}

export interface CoachCourseSummary {
  id: number
  name: string
  stage: CourseStage
  passed: boolean
  best_pct: number | null
  round: number
  done_count: number
  required_count: number
}

export interface CoachCourseListResponse {
  items: CoachCourseSummary[]
}

export interface CoachCourseMaterial {
  id: number
  title: string
  type: MaterialType
  category: string
  duration_sec: number | null
  required: boolean
  completed: boolean
  last_pos_sec: number
}

export interface CoachCourseDetail extends CoachCourseSummary {
  draw_count: number | null
  duration_min: number | null
  pass_pct: number | null
  materials: CoachCourseMaterial[]
}

export interface CoachMaterialDetail {
  id: number
  course_id: number
  title: string
  type: MaterialType
  duration_sec: number | null
  body_html?: string | null
  min_stay_sec?: number
}

export interface MaterialOpenResponse {
  play_nonce: string
  round: number
  resume_pos_sec: number
  max_pos_sec: number
  completed: boolean
  beat_interval_sec: number
  hls_url?: string
  quality?: '720p' | '540p' | string
}

export interface VideoHeartbeatResponse {
  accepted_pos_sec: number
  max_pos_sec: number
  completed: boolean
  course_stage: CourseStage
}

export interface DocCompleteResponse {
  completed: boolean
  remaining_sec: number
  course_stage: CourseStage
}

export interface CourseExamHistoryItem {
  id: number
  attempt_no: number
  submitted_at: string | null
  score_pct: number | null
  passed: boolean | null
  submit_reason: SubmitReason | null
  voided: boolean
}

export interface CourseExamListResponse {
  items: CourseExamHistoryItem[]
}

export interface ExamOption {
  key: string
  text: string
}

export interface ExamActiveItem {
  seq: number
  type: 'single' | 'multiple' | 'judge'
  stem: string
  options: ExamOption[]
  chosen: string[]
}

export interface ExamActiveResponse {
  id: number
  course_id: number
  course_name: string
  attempt_no: number
  server_now: string
  deadline_at: string
  leave_count: number
  items: ExamActiveItem[]
}
