import { execFileSync } from 'node:child_process'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { expect, test, type Page } from '@playwright/test'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const REPO_ROOT = path.resolve(__dirname, '../..')
const API_DIR = path.resolve(REPO_ROOT, 'api')
const PYTHON_BIN = path.resolve(API_DIR, '.venv/bin/python')

function resetDemoDatabase(): void {
  execFileSync(PYTHON_BIN, ['-m', 'app.seed', '--demo', '--reset'], {
    cwd: API_DIR,
    stdio: 'pipe',
  })
}

async function loginCoach(
  page: Page,
  phone: string,
  name: string,
  pin: string,
): Promise<void> {
  await page.goto('/login')
  await page.locator('#login-phone').fill(phone)
  await page.locator('#login-name').fill(name)
  await page.locator('#login-pin').fill(pin)

  const checkbox = page.locator('.privacy-check input[type="checkbox"]')
  if (!(await checkbox.isChecked())) {
    await checkbox.check()
  }

  await page.getByRole('button', { name: '登录' }).click()
  await expect(page).toHaveURL(/\/courses$/)
}

async function completeDemoCourseAndStartExam(page: Page): Promise<number> {
  // Open 演示课
  await page.getByRole('button', { name: /演示课/ }).click()
  await expect(page).toHaveURL(/\/courses\/\d+$/)

  // Complete both published demo doc materials (min_stay_sec = 1)
  await page.getByRole('button', { name: /教学理论基础要点/ }).click()
  await expect(page.getByTestId('material-completed')).toBeVisible({ timeout: 10_000 })

  await page.getByRole('button', { name: /下一节：雪场教学安全规范/ }).click()
  await expect(page.getByTestId('material-completed')).toBeVisible({ timeout: 10_000 })

  await page.getByRole('button', { name: '返回课程' }).first().click()
  await expect(page).toHaveURL(/\/courses\/\d+$/)

  // Start exam via the course exam button + pre-exam notice modal
  const examBtn = page.getByTestId('exam-action-btn')
  await expect(examBtn).toBeEnabled()
  await examBtn.click()
  await expect(page.getByText('考前须知')).toBeVisible()
  await page.getByRole('button', { name: '确认开始考试' }).click()

  await expect(page).toHaveURL(/\/exam\/\d+$/)
  await expect(page.getByTestId('exam-question-card')).toBeVisible()

  const match = page.url().match(/\/exam\/(\d+)$/)
  expect(match).toBeTruthy()
  return Number(match![1])
}

function parseCountdownSeconds(text: string): number {
  const match = text.match(/(\d+):(\d{2})(?::(\d{2}))?/)
  if (!match) {
    throw new Error(`Unable to parse countdown text: ${text}`)
  }
  if (match[3] !== undefined) {
    return Number(match[1]) * 3600 + Number(match[2]) * 60 + Number(match[3])
  }
  return Number(match[1]) * 60 + Number(match[2])
}

async function simulateVisibilityLeave(page: Page, examId: number, durationMs: number): Promise<void> {
  const leaveResponsePromise = page.waitForResponse(
    (res) =>
      res.url().includes(`/api/exams/${examId}/events`) &&
      res.request().method() === 'POST' &&
      (res.request().postData() ?? '').includes('"leave"'),
  )

  await page.evaluate(() => {
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => true })
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      get: () => 'hidden',
    })
    document.dispatchEvent(new Event('visibilitychange'))
  })

  const leaveRes = await leaveResponsePromise
  expect(leaveRes.status()).toBe(200)

  await page.waitForTimeout(durationMs)

  const returnResponsePromise = page.waitForResponse(
    (res) =>
      res.url().includes(`/api/exams/${examId}/events`) &&
      res.request().method() === 'POST' &&
      (res.request().postData() ?? '').includes('"return"'),
  )

  await page.evaluate(() => {
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => false })
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      get: () => 'visible',
    })
    document.dispatchEvent(new Event('visibilitychange'))
  })

  const returnRes = await returnResponsePromise
  expect(returnRes.status()).toBe(200)
}

test.describe('教练端考试与结果 (T-20)', () => {
  test.beforeEach(() => {
    resetDemoDatabase()
  })

  test('断网答 2 题，恢复后自动补交', async ({ page, context }) => {
    const consoleLogs: string[] = []
    page.on('console', (msg) => {
      consoleLogs.push(msg.text())
    })

    await loginCoach(page, '13800000001', '测试甲', '246810')
    await completeDemoCourseAndStartExam(page)

    const q1Stem = (await page.getByTestId('exam-question-stem').textContent())?.trim() ?? ''

    // Go offline before answering 2 questions
    await context.setOffline(true)
    await expect(page.getByText('网络已断开，正在重连…')).toBeVisible()

    // Q1: click option 0 then change to option 1 while offline (queue keeps only latest for Q1)
    const q1Opt0 = page.getByTestId('exam-option-0')
    const q1Opt1 = page.getByTestId('exam-option-1')
    const q1Type = (await page.getByTestId('exam-question-type').textContent())?.trim()
    await q1Opt0.click()
    await q1Opt1.click()

    const q1ExpectedKeys: string[] = []
    if (q1Type === '多选题') {
      q1ExpectedKeys.push(
        (await q1Opt0.getAttribute('data-option-key'))!,
        (await q1Opt1.getAttribute('data-option-key'))!,
      )
    } else {
      q1ExpectedKeys.push((await q1Opt1.getAttribute('data-option-key'))!)
    }

    await expect(page.getByTestId('item-save-status')).toContainText('保存失败，重试中')
    await expect(page.getByTestId('exam-sync-status')).toContainText('1 题未同步')

    // Move to Q2 and answer option 0 while still offline
    await page.getByTestId('exam-next-btn').click()
    await expect(page.getByTestId('exam-question-seq')).toContainText('第 2 / 4 题')

    const q2Opt0 = page.getByTestId('exam-option-0')
    const q2ExpectedKey = (await q2Opt0.getAttribute('data-option-key'))!
    await q2Opt0.click()

    await expect(page.getByTestId('item-save-status')).toContainText('保存失败，重试中')
    await expect(page.getByTestId('exam-sync-status')).toContainText('2 题未同步')

    // Restore network -> queued answers flush automatically
    await context.setOffline(false)
    await expect(page.getByTestId('exam-sync-status')).toContainText('已保存', {
      timeout: 15_000,
    })
    await expect(page.getByTestId('item-save-status')).toContainText('已保存')

    // Reload page and confirm both answers persisted on the server
    await page.reload()
    await expect(page.getByTestId('exam-question-card')).toBeVisible()
    await expect(page.getByTestId('exam-progress')).toContainText('已答 2 / 4')

    for (const key of q1ExpectedKeys) {
      await expect(page.locator(`[data-option-key="${key}"]`)).toHaveAttribute(
        'aria-pressed',
        'true',
      )
    }

    await page.getByTestId('sheet-item-2').click()
    await expect(page.getByTestId('exam-question-seq')).toContainText('第 2 / 4 题')
    await expect(page.locator(`[data-option-key="${q2ExpectedKey}"]`)).toHaveAttribute(
      'aria-pressed',
      'true',
    )

    // Never print exam content to console (T-20 rule)
    expect(consoleLogs.join('\n')).not.toContain(q1Stem)
  })

  test('刷新页面后答案和剩余时间正确', async ({ page }) => {
    await loginCoach(page, '13800000001', '测试甲', '246810')
    const examId = await completeDemoCourseAndStartExam(page)

    // Answer Q1 and wait for save confirmation
    const q1Opt0 = page.getByTestId('exam-option-0')
    const q1Key = (await q1Opt0.getAttribute('data-option-key'))!
    await q1Opt0.click()
    await expect(page.getByTestId('item-save-status')).toContainText('已保存')

    // Answer Q2 and wait for save confirmation
    await page.getByTestId('exam-next-btn').click()
    const q2Opt1 = page.getByTestId('exam-option-1')
    const q2Key = (await q2Opt1.getAttribute('data-option-key'))!
    await q2Opt1.click()
    await expect(page.getByTestId('item-save-status')).toContainText('已保存')

    await page.waitForTimeout(2200)

    // Reload and capture server_now & deadline_at from GET /api/exams/:id
    const examFetchPromise = page.waitForResponse(
      (res) => res.url().endsWith(`/api/exams/${examId}`) && res.request().method() === 'GET',
    )
    await page.reload()
    const examFetchRes = await examFetchPromise
    expect(examFetchRes.status()).toBe(200)
    const examJson = (await examFetchRes.json()) as {
      server_now: string
      deadline_at: string
    }

    await expect(page.getByTestId('exam-question-card')).toBeVisible()
    await expect(page.getByTestId('exam-progress')).toContainText('已答 2 / 4')

    // Verify countdown matches server remaining time (within 2 seconds tolerance)
    const serverRemainingSec = Math.ceil(
      (Date.parse(examJson.deadline_at) - Date.parse(examJson.server_now)) / 1000,
    )
    const countdownText = (await page.getByTestId('exam-countdown').textContent()) ?? ''
    const displayedSec = parseCountdownSeconds(countdownText)
    expect(displayedSec).toBeGreaterThan(0)
    expect(displayedSec).toBeLessThan(30 * 60)
    expect(Math.abs(displayedSec - serverRemainingSec)).toBeLessThanOrEqual(2)

    // Verify Q1 and Q2 answers restored accurately
    await expect(page.locator(`[data-option-key="${q1Key}"]`)).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    await page.getByTestId('sheet-item-2').click()
    await expect(page.locator(`[data-option-key="${q2Key}"]`)).toHaveAttribute(
      'aria-pressed',
      'true',
    )
  })

  test('离开 6 秒三次后自动跳到结果页', async ({ page }) => {
    await loginCoach(page, '13800000001', '测试甲', '246810')
    const examId = await completeDemoCourseAndStartExam(page)

    // Leave #1 (~5.8s > 5s threshold)
    await simulateVisibilityLeave(page, examId, 5800)
    await expect(page.getByTestId('exam-leave-count')).toContainText('切屏 1 / 3')
    await expect(page.getByTestId('exam-leave-warning')).toContainText(
      '已离开 1 次，满 3 次将自动交卷',
    )

    // Leave #2 (~5.8s > 5s threshold)
    await simulateVisibilityLeave(page, examId, 5800)
    await expect(page.getByTestId('exam-leave-count')).toContainText('切屏 2 / 3')
    await expect(page.getByTestId('exam-leave-warning')).toContainText(
      '已离开 2 次，满 3 次将自动交卷',
    )

    // Leave #3 (~5.8s > 5s threshold) -> auto-submit & redirect to result page
    await simulateVisibilityLeave(page, examId, 5800)
    await expect(page).toHaveURL(new RegExp(`/exam/${examId}/result$`))

    const notice = page.getByTestId('auto-submit-notice')
    await expect(notice).toBeVisible()
    await expect(notice).toContainText('离开页面满 3 次，已自动交卷')
    await expect(notice).toContainText('如属误判，请联系管理员')
  })

  test('未及格页不出现正确答案，并能点进重学资料', async ({ page }) => {
    await loginCoach(page, '13800000001', '测试甲', '246810')
    const examId = await completeDemoCourseAndStartExam(page)

    // Submit with all questions unanswered -> guaranteed 0% fail & non-empty relearn list
    await page.getByTestId('exam-submit-btn').click()
    const submitModal = page.getByTestId('submit-confirm-modal')
    await expect(submitModal).toBeVisible()
    await expect(submitModal).toContainText('还有 4 题未作答')

    await page.getByTestId('confirm-submit-btn').click()
    await expect(page).toHaveURL(new RegExp(`/exam/${examId}/result$`))

    // Failed result headline
    await expect(page.getByTestId('result-headline')).toContainText('未及格')
    await expect(page.getByTestId('result-headline')).toContainText('及格线 80%')

    // Strict R-44 / T-20 #3 check: no correct answers or analysis rendered
    await expect(page.getByTestId('revealed-answer')).toHaveCount(0)
    await expect(page.getByTestId('revealed-analysis')).toHaveCount(0)
    const bodyText = await page.locator('body').innerText()
    expect(bodyText).not.toContain('正确答案')
    expect(bodyText).not.toContain('解析：')

    // Relearn materials visible and clickable -> navigates to /materials/:id
    const relearnSection = page.getByTestId('relearn-section')
    await expect(relearnSection).toBeVisible()
    const firstRelearnBtn = relearnSection.locator('[data-testid^="relearn-item-"]').first()
    await expect(firstRelearnBtn).toBeVisible()
    const targetTestId = await firstRelearnBtn.getAttribute('data-testid')
    const expectedMaterialId = targetTestId?.replace('relearn-item-', '')
    expect(expectedMaterialId).toBeTruthy()

    await firstRelearnBtn.click()
    await expect(page).toHaveURL(new RegExp(`/materials/${expectedMaterialId}`))
    await expect(page.locator('.topbar-title')).toBeVisible()
  })
})
