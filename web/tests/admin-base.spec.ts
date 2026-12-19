import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { expect, test, type APIRequestContext, type Page } from '@playwright/test'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const REPO_ROOT = path.resolve(__dirname, '../..')
const API_DIR = path.resolve(REPO_ROOT, 'api')
const PYTHON_BIN = process.env.E2E_PYTHON_BIN || path.resolve(API_DIR, '.venv/bin/python')
const API_BASE = process.env.E2E_API_BASE || 'http://127.0.0.1:8000'

test.use({
  viewport: { width: 1280, height: 800 },
})

function resetDemoDatabase(): void {
  execFileSync(PYTHON_BIN, ['-m', 'app.seed', '--demo', '--reset'], {
    cwd: API_DIR,
    env: process.env,
    stdio: 'pipe',
  })
}

function buildXlsxViaPython(outputPath: string, sheetName: string, rows: Array<Array<string | number | null>>): void {
  const script = `
import json, sys, openpyxl
out_path, sheet_name, rows_json = sys.argv[1], sys.argv[2], sys.argv[3]
rows = json.loads(rows_json)
wb = openpyxl.Workbook()
ws = wb.active
ws.title = sheet_name
for row in rows:
    ws.append(row)
wb.save(out_path)
wb.close()
`
  execFileSync(PYTHON_BIN, ['-c', script, outputPath, sheetName, JSON.stringify(rows)], {
    cwd: API_DIR,
    stdio: 'pipe',
  })
}

async function loginAdmin(page: Page, username: string, password: string): Promise<void> {
  await page.goto('/admin/login')
  await page.locator('#admin-username').fill(username)
  await page.locator('#admin-password').fill(password)
  await page.getByTestId('admin-login-submit').click()
}

async function logoutAdmin(page: Page): Promise<void> {
  await page.getByTestId('topbar-logout-btn').click()
  await expect(page).toHaveURL(/\/admin\/login/)
}

async function seedPublishedDocAndQuestions(
  request: APIRequestContext,
  courseId: number,
  courseName: string,
): Promise<void> {
  const loginRes = await request.post(`${API_BASE}/api/auth/admin/login`, {
    headers: { 'X-Requested-With': 'wanlong' },
    data: { username: 'demo_admin', password: 'DemoAdmin#2026' },
  })
  expect(loginRes.status()).toBe(200)

  const catsRes = await request.get(`${API_BASE}/api/admin/courses/${courseId}/categories`)
  expect(catsRes.status()).toBe(200)
  const catsJson = (await catsRes.json()) as { items: Array<{ id: number; name: string }> }
  const theoryCat = catsJson.items.find((c) => c.name === '教学理论') ?? catsJson.items[0]
  expect(theoryCat).toBeTruthy()

  // 1. Create and publish a doc material in 教学理论
  const matRes = await request.post(`${API_BASE}/api/admin/materials`, {
    headers: { 'X-Requested-With': 'wanlong' },
    data: {
      course_id: courseId,
      category_id: theoryCat!.id,
      title: '发布校验演示图文',
      body_html: '<p>这是用于验证课程发布的教学理论演示图文。</p>',
      min_stay_sec: 1,
      sort: 1,
    },
  })
  expect(matRes.status()).toBe(201)
  const matJson = (await matRes.json()) as { id: number }

  const pubMatRes = await request.post(`${API_BASE}/api/admin/materials/${matJson.id}/publish`, {
    headers: { 'X-Requested-With': 'wanlong' },
  })
  expect(pubMatRes.status()).toBe(200)

  // 2. Import 4 single-choice questions into 教学理论 and approve them
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wl-t21-q-'))
  const xlsxPath = path.join(tmpDir, 'questions.xlsx')
  try {
    buildXlsxViaPython(xlsxPath, '题库', [
      ['课程名称', '题型', '题干', '选项A', '选项B', '选项C', '选项D', '选项E', '选项F', '答案', '类别', '解析', '来源题号', '备注'],
      [courseName, '单选', '演示发布测试题1', '选项一', '选项二', '选项三', '', '', '', 'A', theoryCat!.name, '解析1', 'T21-Q1', ''],
      [courseName, '单选', '演示发布测试题2', '选项一', '选项二', '选项三', '', '', '', 'B', theoryCat!.name, '解析2', 'T21-Q2', ''],
      [courseName, '单选', '演示发布测试题3', '选项一', '选项二', '选项三', '', '', '', 'C', theoryCat!.name, '解析3', 'T21-Q3', ''],
      [courseName, '单选', '演示发布测试题4', '选项一', '选项二', '选项三', '', '', '', 'A', theoryCat!.name, '解析4', 'T21-Q4', ''],
    ])

    const previewRes = await request.post(`${API_BASE}/api/admin/imports/questions`, {
      headers: { 'X-Requested-With': 'wanlong' },
      multipart: {
        file: {
          name: 'questions.xlsx',
          mimeType: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
          buffer: fs.readFileSync(xlsxPath),
        },
      },
    })
    expect(previewRes.status()).toBe(201)
    const previewJson = (await previewRes.json()) as { id: string; report: { blocking: unknown[] } }
    expect(previewJson.report.blocking).toHaveLength(0)

    const commitRes = await request.post(`${API_BASE}/api/admin/imports/${previewJson.id}/commit`, {
      headers: { 'X-Requested-With': 'wanlong' },
      data: {},
    })
    expect(commitRes.status()).toBe(200)

    const listQRes = await request.get(`${API_BASE}/api/admin/questions?course_id=${courseId}&page_size=100`)
    expect(listQRes.status()).toBe(200)
    const listQJson = (await listQRes.json()) as { items: Array<{ id: number }> }
    expect(listQJson.items.length).toBeGreaterThanOrEqual(4)

    const approveRes = await request.post(`${API_BASE}/api/admin/questions/approve`, {
      headers: { 'X-Requested-With': 'wanlong' },
      data: { ids: listQJson.items.map((q) => q.id) },
    })
    expect(approveRes.status()).toBe(200)
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true })
  }
}

test.describe('后台框架、名单、导入与课程配置 (T-21)', () => {
  test.beforeEach(() => {
    resetDemoDatabase()
  })

  test('队长登录后看不到课程菜单，直接输入 /admin/courses 显示无权访问（并校验分校长与管理员菜单）', async ({
    page,
  }) => {
    // 1. 队长 (demo_team)
    await loginAdmin(page, 'demo_team', 'DemoAdmin#2026')
    await expect(page).toHaveURL(/\/admin\/?$/)
    await expect(page.getByTestId('topbar-role')).toHaveText('队长')
    await expect(page.getByTestId('topbar-scope')).toContainText('一分校')
    await expect(page.getByTestId('topbar-scope')).toContainText('1队')

    // Allowed menus visible
    await expect(page.getByTestId('nav-dashboard')).toBeVisible()
    await expect(page.getByTestId('nav-coaches')).toBeVisible()
    await expect(page.getByTestId('nav-exams')).toBeVisible()

    // Admin-only menus hidden
    for (const hiddenKey of [
      'nav-courses',
      'nav-coaches-import',
      'nav-materials',
      'nav-questions',
      'nav-users',
      'nav-settings',
      'nav-audit',
    ]) {
      await expect(page.getByTestId(hiddenKey)).toHaveCount(0)
    }

    // Directly entering /admin/courses renders 「无权访问」
    await page.goto('/admin/courses')
    await expect(page.getByTestId('forbidden-page')).toBeVisible()
    await expect(page.getByTestId('forbidden-page')).toContainText('无权访问')

    await logoutAdmin(page)

    // 2. 分校长 (demo_branch)
    await loginAdmin(page, 'demo_branch', 'DemoAdmin#2026')
    await expect(page).toHaveURL(/\/admin\/?$/)
    await expect(page.getByTestId('topbar-role')).toHaveText('分校长')
    await expect(page.getByTestId('nav-dashboard')).toBeVisible()
    await expect(page.getByTestId('nav-coaches')).toBeVisible()
    await expect(page.getByTestId('nav-exams')).toBeVisible()
    await expect(page.getByTestId('nav-courses')).toHaveCount(0)
    await expect(page.getByTestId('nav-users')).toHaveCount(0)

    await page.goto('/admin/users')
    await expect(page.getByTestId('forbidden-page')).toBeVisible()
    await expect(page.getByTestId('forbidden-page')).toContainText('无权访问')

    await logoutAdmin(page)

    // 3. 管理员 (demo_admin) sees all menus
    await loginAdmin(page, 'demo_admin', 'DemoAdmin#2026')
    await expect(page).toHaveURL(/\/admin\/?$/)
    await expect(page.getByTestId('topbar-role')).toHaveText('管理员')
    for (const navKey of [
      'nav-dashboard',
      'nav-coaches',
      'nav-coaches-import',
      'nav-courses',
      'nav-materials',
      'nav-questions',
      'nav-exams',
      'nav-users',
      'nav-settings',
      'nav-audit',
    ]) {
      await expect(page.getByTestId(navKey)).toBeVisible()
    }
  })

  test('花名册导入有阻断错误时标红且禁止提交；无阻断错误时 4 步向导完成导入', async ({ page }) => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wl-t21-roster-'))
    const badRosterPath = path.join(tmpDir, 'roster-blocked.xlsx')
    const goodRosterPath = path.join(tmpDir, 'roster-valid.xlsx')

    try {
      const headers = ['编号', '姓名', '板型', '计提等级', '分校', '队伍', '职务', '电话', '状态']

      // Roster with blocking errors (duplicate phone + invalid phone)
      buildXlsxViaPython(badRosterPath, '教练花名册', [
        headers,
        ['E001', '示例教练甲', '单板', 'A级', '一分校', '1队', '教练', '13900001001', '在岗可约'],
        ['E002', '示例教练乙', '双板', 'A级', '一分校', '1队', '教练', '13900001001', '在岗可约'],
        ['E003', '示例教练丙', '单板', 'B级', '二分校', '2队', '教练', '12345', '在岗可约'],
      ])

      // Valid roster (no blocking errors, includes one NO_PHONE warning)
      buildXlsxViaPython(goodRosterPath, '教练花名册', [
        headers,
        ['E101', '导入新教练甲', '单板', 'A级', '一分校', '1队', '教练', '13900002001', '在岗可约'],
        ['E102', '导入新教练乙', '双修', 'B级', '二分校', '2队', '教练', '', '在岗可约'],
      ])

      await loginAdmin(page, 'demo_admin', 'DemoAdmin#2026')
      await page.getByTestId('nav-coaches-import').click()
      await expect(page).toHaveURL(/\/admin\/coaches\/import/)

      // Part A: Upload invalid roster -> blocking errors shown in red & next button disabled
      await page.getByTestId('roster-file-input').setInputFiles(badRosterPath)
      await page.getByTestId('roster-upload-btn').click()

      await expect(page.getByTestId('wizard-step-2')).toBeVisible()
      await expect(page.getByTestId('blocking-errors-banner')).toBeVisible()
      await expect(page.getByTestId('blocking-errors-panel')).toBeVisible()
      await expect(page.getByTestId('blocking-errors-panel')).toContainText('手机号重复')
      await expect(page.getByTestId('blocking-errors-panel')).toContainText('手机号格式')
      await expect(page.getByTestId('wizard-next-step3-btn')).toBeDisabled()

      // Part B: Re-upload valid roster -> complete all 4 steps
      await page.getByRole('button', { name: '重新上传' }).click()
      await expect(page.getByTestId('wizard-step-1')).toBeVisible()

      await page.getByTestId('roster-file-input').setInputFiles(goodRosterPath)
      await page.getByTestId('roster-upload-btn').click()

      await expect(page.getByTestId('wizard-step-2')).toBeVisible()
      await expect(page.getByTestId('blocking-count')).toHaveText('0')
      await expect(page.getByTestId('warnings-panel')).toContainText('无手机号')
      await expect(page.getByTestId('wizard-next-step3-btn')).toBeEnabled()

      // Step 3: Select update mode & commit
      await page.getByTestId('wizard-next-step3-btn').click()
      await expect(page.getByTestId('wizard-step-3')).toBeVisible()
      await expect(page.getByTestId('mode-update-radio')).toBeChecked()
      await page.getByTestId('wizard-commit-btn').click()

      // Step 4: Completion summary
      await expect(page.getByTestId('wizard-step-4')).toBeVisible()
      await expect(page.getByTestId('commit-created')).toHaveText('2')

      // Navigate back to coaches list & confirm imported coach appears
      await page.getByTestId('back-to-coaches-btn').click()
      await expect(page).toHaveURL(/\/admin\/coaches$/)
      await expect(page.getByTestId('coaches-table')).toContainText('导入新教练甲')
      await expect(page.getByTestId('coaches-table')).toContainText('139****2001')
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true })
    }
  })

  test('课程页新建课程显示中文阻断清单并带跳转，补齐条件后课程可以发布', async ({
    page,
    request,
  }) => {
    await loginAdmin(page, 'demo_admin', 'DemoAdmin#2026')
    await page.getByTestId('nav-courses').click()
    await expect(page).toHaveURL(/\/admin\/courses$/)

    // Create a brand new course (D-02/D-05: no defaults)
    const courseName = 'T21发布校验新课程'
    await page.getByTestId('create-course-btn').click()
    await expect(page.getByTestId('create-course-modal')).toBeVisible()
    await page.getByTestId('new-course-name-input').fill(courseName)
    await page.getByTestId('confirm-create-course-btn').click()

    await expect(page).toHaveURL(/\/admin\/courses\/\d+$/)
    const match = /\/admin\/courses\/(\d+)$/.exec(page.url())
    expect(match).toBeTruthy()
    const courseId = Number(match![1])

    // Verify unpublished status & disabled publish button & Chinese blocker list
    await expect(page.getByTestId('course-publish-status')).toHaveText('未发布')
    await expect(page.getByTestId('publish-course-btn')).toBeDisabled()

    const blockersPanel = page.getByTestId('publish-blockers-panel')
    await expect(blockersPanel).toBeVisible()
    await expect(page.getByTestId('blocker-item-NO_PASS_PCT')).toContainText('没有设置及格线')
    await expect(page.getByTestId('blocker-item-NO_DRAW_COUNT')).toContainText('没有设置抽题数')
    await expect(page.getByTestId('blocker-item-NO_DURATION')).toContainText('没有设置考试时长')
    await expect(page.getByTestId('blocker-item-NOT_ENOUGH_QUESTIONS')).toContainText('启用题目数不足抽题数')
    await expect(page.getByTestId('blocker-item-NO_MATERIAL')).toContainText('至少需要 1 份已发布资料')
    await expect(page.getByTestId('blocker-item-NO_TARGET')).toContainText('没有设置必修范围')

    // Click 「去设置范围」 jump button -> switches to targets tab & saves all-staff target
    await page.getByTestId('blocker-jump-NO_TARGET').click()
    await expect(page.getByTestId('panel-targets')).toBeVisible()
    await page.getByTestId('add-all-staff-target-btn').click()
    await page.getByTestId('save-targets-btn').click()
    await expect(page.getByTestId('blocker-item-NO_TARGET')).toHaveCount(0)
    await expect(page.getByTestId('matched-coach-count')).not.toHaveText('0 人')

    // Click 「去设置」 on NO_PASS_PCT -> jumps back to basic tab and focuses pass_pct
    await page.getByTestId('blocker-jump-NO_PASS_PCT').click()
    await expect(page.getByTestId('panel-basic')).toBeVisible()
    await page.getByTestId('course-pass-pct-input').fill('80')
    await page.getByTestId('course-duration-min-input').fill('30')
    await page.getByTestId('save-course-basic-btn').click()

    await expect(page.getByTestId('blocker-item-NO_PASS_PCT')).toHaveCount(0)
    await expect(page.getByTestId('blocker-item-NO_DURATION')).toHaveCount(0)

    // Seed published material + 4 approved active questions via admin API
    await seedPublishedDocAndQuestions(request, courseId, courseName)

    // Refresh course detail, set draw_count=2, save -> all blockers cleared!
    await page.getByRole('button', { name: '刷新检查' }).click()
    await expect(page.getByTestId('draw-count-hint')).toContainText('题库共 4 题，最多可抽 4 题')
    await page.getByTestId('course-draw-count-input').fill('2')
    await page.getByTestId('save-course-basic-btn').click()

    await expect(page.getByTestId('publish-blockers-panel')).toHaveCount(0)
    await expect(page.getByTestId('publish-ready-banner')).toBeVisible()
    await expect(page.getByTestId('publish-course-btn')).toBeEnabled()

    // Click Publish -> course becomes 已发布!
    await page.getByTestId('publish-course-btn').click()
    await expect(page.getByTestId('course-publish-status')).toHaveText('已发布')
  })
})
