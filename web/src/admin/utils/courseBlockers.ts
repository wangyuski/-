export type BlockerActionTarget =
  | { kind: 'tab'; tab: 'basic' | 'targets' | 'categories' | 'materials' | 'questions'; focusId?: string }
  | { kind: 'route'; path: string; query?: Record<string, string> }

export interface TranslatedBlocker {
  code: string
  message: string
  actionLabel: string
  target: BlockerActionTarget
  secondaryRoute?: { label: string; path: string }
}

export function translatePublishBlocker(code: string, courseId: number): TranslatedBlocker {
  switch (code) {
    case 'NO_PASS_PCT':
      return {
        code,
        message: '没有设置及格线',
        actionLabel: '去设置',
        target: { kind: 'tab', tab: 'basic', focusId: 'course-pass-pct' },
        secondaryRoute: { label: '或去系统设置配全局及格线', path: '/settings' },
      }
    case 'NO_DRAW_COUNT':
      return {
        code,
        message: '没有设置抽题数',
        actionLabel: '去设置',
        target: { kind: 'tab', tab: 'basic', focusId: 'course-draw-count' },
      }
    case 'NO_DURATION':
      return {
        code,
        message: '没有设置考试时长',
        actionLabel: '去设置',
        target: { kind: 'tab', tab: 'basic', focusId: 'course-duration-min' },
      }
    case 'NOT_ENOUGH_QUESTIONS':
      return {
        code,
        message: '启用题目数不足抽题数',
        actionLabel: '去题库',
        target: { kind: 'route', path: '/questions', query: { course_id: String(courseId) } },
      }
    case 'NO_MATERIAL':
      return {
        code,
        message: '至少需要 1 份已发布资料',
        actionLabel: '去资料',
        target: { kind: 'route', path: '/materials', query: { course_id: String(courseId) } },
      }
    case 'CATEGORY_WITHOUT_MATERIAL':
      return {
        code,
        message: '有启用题目所属类别缺少已发布资料',
        actionLabel: '去资料',
        target: { kind: 'route', path: '/materials', query: { course_id: String(courseId) } },
      }
    case 'NO_TARGET':
      return {
        code,
        message: '没有设置必修范围',
        actionLabel: '去设置范围',
        target: { kind: 'tab', tab: 'targets' },
      }
    default:
      return {
        code,
        message: `未满足发布条件（${code}）`,
        actionLabel: '去检查',
        target: { kind: 'tab', tab: 'basic' },
      }
  }
}

export function translateCourseWarning(code: string): string {
  switch (code) {
    case 'DRAW_OVER_HALF':
      return '抽题数超过启用题数的 50%，重考重复率较高（不拦截发布）'
    default:
      return code
  }
}
