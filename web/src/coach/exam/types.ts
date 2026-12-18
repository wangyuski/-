import type { ExamActiveItem, ExamActiveResponse, ExamOption, SubmitReason } from '../../shared/types'

export type { ExamActiveItem, ExamActiveResponse, ExamOption, SubmitReason }

export type ExamQuestionType = 'single' | 'multiple' | 'judge'
export type ExamEventType = 'leave' | 'return' | 'reconnect'
export type ItemSaveStatus = 'idle' | 'saving' | 'saved' | 'pending'

export interface SaveExamItemResponse {
  saved: boolean
  answered_count: number
  server_now?: string
}

export interface SaveExamItemResult {
  data: SaveExamItemResponse
  serverTimeMs: number | null
  exactServerTime: boolean
}

export interface ExamEventResponse {
  leave_count: number
  closed: boolean
}

export interface ExamResultItem {
  seq: number
  stem: string
  type: ExamQuestionType
  options: ExamOption[]
  chosen: string[]
  correct: boolean
  answer?: string[]
  analysis?: string | null
}

export interface RelearnItem {
  material_id: number
  title: string
  category: string
  completed: boolean
}

export interface ExamResultResponse {
  id: number
  course_id: number
  attempt_no: number
  submitted_at: string
  submit_reason: SubmitReason
  correct_count: number
  total_count: number
  points: number
  full_points: number
  score_pct: number
  pass_pct: number
  passed: boolean
  voided: boolean
  leave_count: number
  answers_revealed: boolean
  items: ExamResultItem[]
  relearn: RelearnItem[]
}

const OPTION_LETTERS = ['A', 'B', 'C', 'D', 'E', 'F']

export function optionDisplayLetter(index: number): string {
  return OPTION_LETTERS[index] ?? String.fromCharCode(65 + index)
}

export function questionTypeLabel(type: ExamQuestionType): string {
  if (type === 'multiple') return '多选题'
  if (type === 'judge') return '判断题'
  return '单选题'
}

export function formatKeysAsDisplayLabels(options: ExamOption[], keys: string[]): string {
  if (!keys.length) return '未作答'
  const keySet = new Set(keys)
  const matched: string[] = []
  options.forEach((opt, idx) => {
    if (keySet.has(opt.key)) {
      matched.push(optionDisplayLetter(idx))
    }
  })
  return matched.length > 0 ? matched.join('、') : keys.join('、')
}

export function hasRevealedAnswer(
  item: ExamResultItem,
): item is ExamResultItem & { answer: string[] } {
  return 'answer' in item && item.answer != null && Array.isArray(item.answer)
}
