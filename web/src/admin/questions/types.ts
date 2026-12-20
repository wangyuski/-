export type QuestionType = 'single' | 'multiple' | 'judge'
export type QuestionStatus = 'pending_review' | 'active' | 'inactive'

export interface QuestionOption {
  key: string
  text: string
}

export interface QuestionRecord {
  id: number
  course_id: number
  course_name: string | null
  category_id: number
  category_name: string | null
  version: number
  type: QuestionType
  stem: string
  options: QuestionOption[]
  answer: string[]
  analysis: string | null
  status: QuestionStatus
  source_ref: string | null
  note: string | null
  reviewed_by: number | null
  reviewed_at: string | null
  created_at: string
  updated_at: string
}

export interface QuestionImportIssue {
  row: number
  code: string
  message: string
  course?: string
  answer?: string[]
  answer_texts?: string[]
  other_course?: string
  other_question_id?: number
  other_row?: number
  other_answer?: string[]
  other_answer_texts?: string[]
}

export interface QuestionImportSummary {
  importable: number
  blocking_count: number
  warning_count: number
  STEM_DUPLICATE: number
  CROSS_COURSE_CONFLICT: number
  will_create: number
  will_update: number
  will_skip: number
}

export interface QuestionImportReport {
  total: number
  blocking: QuestionImportIssue[]
  warnings: QuestionImportIssue[]
  summary: QuestionImportSummary
}

export interface QuestionImportPreviewResponse {
  id: string
  report: QuestionImportReport
}

export interface QuestionImportCommitResult {
  created: number
  updated: number
  disabled: number
  skipped: number
}
