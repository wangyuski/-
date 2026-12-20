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

function buildXlsxViaPython(
  outputPath: string,
  sheetName: string,
  rows: Array<Array<string | number | null>>,
): void {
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

function generateShortMp4(outputPath: string, durationSec = 8): void {
  execFileSync(
    'ffmpeg',
    [
      '-y',
      '-f',
      'lavfi',
      '-i',
      `testsrc=duration=${durationSec}:size=640x360:rate=25`,
      '-f',
      'lavfi',
      '-i',
      `sine=frequency=440:duration=${durationSec}`,
      '-c:v',
      'libx264',
      '-preset',
      'ultrafast',
      '-pix_fmt',
      'yuv420p',
      '-c:a',
      'aac',
      '-shortest',
      outputPath,
    ],
    { stdio: 'pipe' },
  )
}

/**
 * Generates a valid MP4 slightly larger than 10 MiB (DEFAULT_CHUNK_SIZE = 10 MiB)
 * by appending a standard ISO BMFF `free` padding atom so chunk 0 = 10 MiB and chunk 1 = ~1 MiB.
 */
function generateMultiChunkMp4(outputPath: string, targetBytes = 11 * 1024 * 1024): void {
  generateShortMp4(outputPath, 5)
  const currentSize = fs.statSync(outputPath).size
  const padSize = Math.max(8, targetBytes - currentSize)

  const header = Buffer.alloc(8)
  header.writeUInt32BE(padSize, 0)
  header.write('free', 4, 'ascii')

  const fd = fs.openSync(outputPath, 'a')
  try {
    fs.writeSync(fd, header)
    const zeroChunk = Buffer.alloc(1024 * 1024)
    let remaining = padSize - 8
    while (remaining > 0) {
      const toWrite = Math.min(remaining, zeroChunk.length)
      fs.writeSync(fd, zeroChunk, 0, toWrite)
      remaining -= toWrite
    }
  } finally {
    fs.closeSync(fd)
  }
}

async function loginAdmin(page: Page, username: string, password: string): Promise<void> {
  await page.goto('/admin/login')
  await page.locator('#admin-username').fill(username)
  await page.locator('#admin-password').fill(password)
  await page.getByTestId('admin-login-submit').click()
  await expect(page).toHaveURL(/\/admin\/?$/)
}

async function logoutAdmin(page: Page): Promise<void> {
  await page.getByTestId('topbar-logout-btn').click()
  await expect(page).toHaveURL(/\/admin\/login/)
}

async function uploadAndTranscodeReadyVideo(
  request: APIRequestContext,
  title: string,
): Promise<{ materialId: number; courseId: number }> {
  const loginRes = await request.post(`${API_BASE}/api/auth/admin/login`, {
    headers: { 'X-Requested-With': 'wanlong' },
    data: { username: 'demo_admin', password: 'DemoAdmin#2026' },
  })
  expect(loginRes.status()).toBe(200)

  const coursesRes = await request.get(`${API_BASE}/api/admin/courses`)
  expect(coursesRes.status()).toBe(200)
  const coursesJson = (await coursesRes.json()) as { items: Array<{ id: number; name: string }> }
  const demoCourse = coursesJson.items.find((c) => c.name === '演示课')
  expect(demoCourse).toBeTruthy()
  const courseId = demoCourse!.id

  const catsRes = await request.get(`${API_BASE}/api/admin/courses/${courseId}/categories`)
  expect(catsRes.status()).toBe(200)
  const catsJson = (await catsRes.json()) as { items: Array<{ id: number; name: string }> }
  const categoryId = catsJson.items[0]!.id

  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wl-t22-vid-'))
  const mp4Path = path.join(tmpDir, 'preview-test.mp4')
  try {
    generateShortMp4(mp4Path, 10)
    const videoBytes = fs.readFileSync(mp4Path)

    const createRes = await request.post(`${API_BASE}/api/admin/uploads`, {
      headers: { 'X-Requested-With': 'wanlong' },
      data: {
        course_id: courseId,
        category_id: categoryId,
        title,
        filename: 'preview-test.mp4',
        size_bytes: videoBytes.length,
      },
    })
    expect(createRes.status()).toBe(201)
    const uploadTask = (await createRes.json()) as { id: string; chunk_size: number }

    const totalChunks = Math.ceil(videoBytes.length / uploadTask.chunk_size)
    for (let i = 0; i < totalChunks; i++) {
      const start = i * uploadTask.chunk_size
      const end = Math.min(videoBytes.length, start + uploadTask.chunk_size)
      const chunkRes = await request.put(
        `${API_BASE}/api/admin/uploads/${uploadTask.id}/chunks/${i}`,
        {
          headers: {
            'X-Requested-With': 'wanlong',
            'Content-Type': 'application/octet-stream',
          },
          data: videoBytes.subarray(start, end),
        },
      )
      expect(chunkRes.status()).toBe(200)
    }

    const completeRes = await request.post(
      `${API_BASE}/api/admin/uploads/${uploadTask.id}/complete`,
      {
        headers: { 'X-Requested-With': 'wanlong' },
      },
    )
    expect(completeRes.status()).toBe(200)
    const completeJson = (await completeRes.json()) as { material_id: number }

    execFileSync(PYTHON_BIN, ['-m', 'worker.transcode', '--once'], {
      cwd: API_DIR,
      env: {
        ...process.env,
        PYTHONPATH: REPO_ROOT,
      },
      stdio: 'pipe',
    })

    return { materialId: completeJson.material_id, courseId }
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true })
  }
}

async function seedSubmittedExamForCoach(
  request: APIRequestContext,
): Promise<{ examId: number; courseId: number }> {
  // Log in as demo coach 测试甲 (一分校 / 1队, 13800000001 / 246810)
  const loginRes = await request.post(`${API_BASE}/api/auth/coach/login`, {
    headers: { 'X-Requested-With': 'wanlong' },
    data: {
      phone: '13800000001',
      name: '测试甲',
      pin: '246810',
      device_id: 'e2e-t22-device',
    },
  })
  expect(loginRes.status()).toBe(200)

  const coursesRes = await request.get(`${API_BASE}/api/courses`)
  expect(coursesRes.status()).toBe(200)
  const coursesJson = (await coursesRes.json()) as { items: Array<{ id: number; name: string }> }
  const demoCourse = coursesJson.items.find((c) => c.name === '演示课')
  expect(demoCourse).toBeTruthy()
  const courseId = demoCourse!.id

  const detailRes = await request.get(`${API_BASE}/api/courses/${courseId}`)
  expect(detailRes.status()).toBe(200)
  const detailJson = (await detailRes.json()) as {
    materials: Array<{ id: number; type: string }>
  }

  // Complete both demo doc materials (min_stay_sec=1)
  for (const mat of detailJson.materials) {
    const openRes = await request.post(`${API_BASE}/api/materials/${mat.id}/open`, {
      headers: { 'X-Requested-With': 'wanlong' },
    })
    expect(openRes.status()).toBe(200)
    const openJson = (await openRes.json()) as { play_nonce: string }

    await new Promise((r) => setTimeout(r, 1150))

    const doneRes = await request.post(`${API_BASE}/api/materials/${mat.id}/doc-complete`, {
      headers: { 'X-Requested-With': 'wanlong' },
      data: { play_nonce: openJson.play_nonce, reached_bottom: true },
    })
    expect(doneRes.status()).toBe(200)
    const doneJson = (await doneRes.json()) as { completed: boolean }
    expect(doneJson.completed).toBe(true)
  }

  // Start exam, answer first question, submit
  const startRes = await request.post(`${API_BASE}/api/courses/${courseId}/exams`, {
    headers: { 'X-Requested-With': 'wanlong' },
  })
  expect(startRes.status()).toBe(201)
  const examJson = (await startRes.json()) as {
    id: number
    items: Array<{ seq: number; options: Array<{ key: string }> }>
  }
  const examId = examJson.id

  if (examJson.items.length > 0 && examJson.items[0]!.options.length > 0) {
    const saveRes = await request.put(`${API_BASE}/api/exams/${examId}/items/1`, {
      headers: { 'X-Requested-With': 'wanlong' },
      data: { chosen: [examJson.items[0]!.options[0]!.key] },
    })
    expect(saveRes.status()).toBe(200)
  }

  const submitRes = await request.post(`${API_BASE}/api/exams/${examId}/submit`, {
    headers: { 'X-Requested-With': 'wanlong' },
  })
  expect(submitRes.status()).toBe(200)

  return { examId, courseId }
}

test.describe('后台内容、题库、成绩与看板 (T-22)', () => {
  test.beforeEach(() => {
    resetDemoDatabase()
  })

  test('上传中途断开后续传成功（刷新后仅补传缺失分片并入队转码）', async ({ page }) => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wl-t22-resume-'))
    const filename = 'resume-demo.mp4'
    const mp4Path = path.join(tmpDir, filename)

    try {
      generateMultiChunkMp4(mp4Path, 11 * 1024 * 1024)
      const fileSize = fs.statSync(mp4Path).size
      expect(fileSize).toBeGreaterThan(10 * 1024 * 1024)

      await loginAdmin(page, 'demo_admin', 'DemoAdmin#2026')
      await page.getByTestId('nav-materials').click()
      await expect(page).toHaveURL(/\/admin\/materials$/)
      await expect(page.getByTestId('materials-page')).toBeVisible()

      // Open upload panel & select course + category
      await page.getByTestId('toggle-video-upload-btn').click()
      await expect(page.getByTestId('video-upload-panel')).toBeVisible()
      await expect(page.getByTestId('upload-course-select')).not.toHaveValue('')
      await expect(page.getByTestId('upload-category-select')).not.toHaveValue('')
      await page.getByTestId('upload-title-input').fill('断点续传测试视频')

      // Run 1: let chunk 0 succeed while simulating network drop on chunk 1
      let run1Chunk0Count = 0
      let run1Chunk1Attempts = 0
      let createdUploadId = ''

      page.on('response', async (resp) => {
        if (resp.request().method() === 'POST' && resp.url().endsWith('/api/admin/uploads')) {
          if (resp.status() === 201) {
            try {
              const body = (await resp.json()) as { id?: string }
              if (body.id) createdUploadId = body.id
            } catch {
              // ignore
            }
          }
        }
      })

      const chunkRoutePattern = '**/api/admin/uploads/*/chunks/*'
      await page.route(chunkRoutePattern, async (route) => {
        const url = route.request().url()
        if (url.endsWith('/chunks/0')) {
          run1Chunk0Count += 1
          await route.continue()
          return
        }
        if (url.endsWith('/chunks/1')) {
          run1Chunk1Attempts += 1
          await route.abort('connectionreset')
          return
        }
        await route.continue()
      })

      await page.getByTestId('video-upload-file-input').setInputFiles(mp4Path)

      // Wait until run 1 finishes with upload interrupted after retries
      const taskRow = page.getByTestId(`upload-task-${filename}`)
      await expect(taskRow).toBeVisible()
      await expect(taskRow.getByTestId('upload-task-status')).toContainText('上传中断', {
        timeout: 30_000,
      })

      expect(createdUploadId).toBeTruthy()
      expect(run1Chunk0Count).toBe(1)
      expect(run1Chunk1Attempts).toBe(3) // 1 initial attempt + 2 automatic retries

      // Verify localStorage stores lightweight resume metadata (no video bytes, no PII)
      const storedRaw = await page.evaluate(() =>
        window.localStorage.getItem('wl_admin_video_uploads_v1'),
      )
      expect(storedRaw).toBeTruthy()
      expect(storedRaw!.length).toBeLessThan(1024)
      expect(storedRaw).toContain(createdUploadId)
      expect(storedRaw).toContain(filename)

      // Remove network fault, reload the page, and verify resumable banner appears
      await page.unroute(chunkRoutePattern)
      await page.reload()
      await expect(page.getByTestId('materials-page')).toBeVisible()
      await expect(page.getByTestId('resumable-uploads-banner')).toBeVisible()
      await expect(page.getByTestId('resumable-uploads-banner')).toContainText(filename)

      // Track Run 2 requests to prove GET /uploads/{id} is called and chunk 0 is NOT re-uploaded
      let run2StatusGetCount = 0
      let run2Chunk0PutCount = 0
      let run2Chunk1PutCount = 0
      let run2CompletePostCount = 0

      page.on('request', (req) => {
        const url = req.url()
        const method = req.method()
        if (method === 'GET' && url.includes(`/api/admin/uploads/${createdUploadId}`)) {
          run2StatusGetCount += 1
        } else if (
          method === 'PUT' &&
          url.includes(`/api/admin/uploads/${createdUploadId}/chunks/0`)
        ) {
          run2Chunk0PutCount += 1
        } else if (
          method === 'PUT' &&
          url.includes(`/api/admin/uploads/${createdUploadId}/chunks/1`)
        ) {
          run2Chunk1PutCount += 1
        } else if (
          method === 'POST' &&
          url.includes(`/api/admin/uploads/${createdUploadId}/complete`)
        ) {
          run2CompletePostCount += 1
        }
      })

      // Ensure upload course & category are loaded before re-selecting the exact same file
      await expect(page.getByTestId('upload-course-select')).not.toHaveValue('')
      await expect(page.getByTestId('upload-category-select')).not.toHaveValue('')

      await page.getByTestId('video-upload-file-input').setInputFiles(mp4Path)

      const resumedTaskRow = page.getByTestId(`upload-task-${filename}`)
      await expect(resumedTaskRow.getByTestId('upload-task-status')).toContainText(
        '已入队转码（本次上传 1/2 片）',
        { timeout: 30_000 },
      )
      await expect(page.getByTestId('materials-notice')).toContainText('断点续传完成')
      await expect(page.getByTestId('resumable-uploads-banner')).toHaveCount(0)

      // Core resume assertions
      expect(run2StatusGetCount).toBeGreaterThanOrEqual(1)
      expect(run2Chunk0PutCount).toBe(0)
      expect(run2Chunk1PutCount).toBe(1)
      expect(run2CompletePostCount).toBe(1)

      // Material now appears in table with status 排队转码 (queued)
      const table = page.getByTestId('materials-table')
      await expect(table).toContainText('断点续传测试视频')
      await expect(table).toContainText('排队转码')
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true })
    }
  })

  test('预览可在 720p 与 540p 间切换（并校验发布删除原片提示）', async ({ page, request }) => {
    const { materialId } = await uploadAndTranscodeReadyVideo(request, '清晰度切换测试视频')

    await loginAdmin(page, 'demo_admin', 'DemoAdmin#2026')
    await page.getByTestId('nav-materials').click()
    await expect(page).toHaveURL(/\/admin\/materials$/)

    const row = page.getByTestId(`material-row-${materialId}`)
    await expect(row).toBeVisible()
    await expect(row).toContainText('清晰度切换测试视频')
    await expect(row).toContainText('待发布')

    // Track preview API calls
    const previewRequests: string[] = []
    page.on('request', (req) => {
      if (req.url().includes(`/api/admin/materials/${materialId}/preview`)) {
        previewRequests.push(req.url())
      }
    })

    // Click preview -> loads 720p by default
    await page.getByTestId(`material-preview-btn-${materialId}`).click()
    const modal = page.getByTestId('video-preview-modal')
    await expect(modal).toBeVisible()
    await expect(page.getByTestId('preview-active-quality')).toHaveText('720p')
    await expect(page.getByTestId('preview-quality-720p')).toHaveAttribute('aria-pressed', 'true')
    await expect(page.getByTestId('preview-hls-url')).toContainText('/720p/index.m3u8')

    // Verify encrypted HLS loads via bundled hls.js
    const videoEl = page.getByTestId('preview-video-element')
    await expect(videoEl).toHaveAttribute('playsinline', '')
    await page.waitForFunction(
      () => {
        const el = document.querySelector('[data-testid="preview-video-element"]') as
          | HTMLVideoElement
          | null
        return Boolean(el && el.readyState >= 1 && Number.isFinite(el.duration) && el.duration >= 5)
      },
      undefined,
      { timeout: 20_000 },
    )

    // Switch to 540p
    const resp540Promise = page.waitForResponse(
      (res) =>
        res.url().includes(`/api/admin/materials/${materialId}/preview?quality=540p`) &&
        res.status() === 200,
    )
    await page.getByTestId('preview-quality-540p').click()
    await resp540Promise

    await expect(page.getByTestId('preview-active-quality')).toHaveText('540p')
    await expect(page.getByTestId('preview-quality-540p')).toHaveAttribute('aria-pressed', 'true')
    await expect(page.getByTestId('preview-quality-720p')).toHaveAttribute('aria-pressed', 'false')
    await expect(page.getByTestId('preview-hls-url')).toContainText('/540p/index.m3u8')

    // Switch back to 720p
    const resp720Promise = page.waitForResponse(
      (res) =>
        res.url().includes(`/api/admin/materials/${materialId}/preview?quality=720p`) &&
        res.status() === 200,
    )
    await page.getByTestId('preview-quality-720p').click()
    await resp720Promise

    await expect(page.getByTestId('preview-active-quality')).toHaveText('720p')
    await expect(page.getByTestId('preview-quality-720p')).toHaveAttribute('aria-pressed', 'true')
    await expect(page.getByTestId('preview-hls-url')).toContainText('/720p/index.m3u8')

    expect(previewRequests.some((u) => u.includes('quality=540p'))).toBe(true)
    expect(previewRequests.filter((u) => u.includes('quality=720p')).length).toBeGreaterThanOrEqual(
      2,
    )

    await page.getByTestId('video-preview-close').click()
    await expect(modal).toHaveCount(0)

    // Verify video publish confirmation modal warns about deleting original file (R-16)
    await page.getByTestId(`material-publish-btn-${materialId}`).click()
    const pubModal = page.getByTestId('publish-video-confirm-modal')
    await expect(pubModal).toBeVisible()
    await expect(pubModal).toContainText('发布后将删除原片，请确认制作人已保留母版')
    await page.getByTestId('confirm-publish-video-btn').click()
    await expect(page.getByTestId(`material-row-${materialId}`)).toContainText('已发布')
  })

  test('题目备注含「请核对」时标黄，且多选题不可批量通过、须打开详情页才能通过', async ({
    page,
  }) => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wl-t22-q-'))
    const xlsxPath = path.join(tmpDir, 't22-questions.xlsx')

    try {
      buildXlsxViaPython(xlsxPath, '题库', [
        [
          '课程名称',
          '题型',
          '题干',
          '选项A',
          '选项B',
          '选项C',
          '选项D',
          '选项E',
          '选项F',
          '答案',
          '类别',
          '解析',
          '来源题号',
          '备注',
        ],
        [
          '演示课',
          '单选',
          'T22单选测试题干',
          '选项一',
          '选项二',
          '选项三',
          '',
          '',
          '',
          'A',
          '教学理论',
          '单选解析',
          'T22-S-01',
          '',
        ],
        [
          '演示课',
          '多选',
          'T22多选冲突测试题干',
          '理解原则',
          '示范动作',
          '练习反馈',
          '安全检查',
          '',
          '',
          'ACD',
          '教学理论',
          '多选解析',
          'T22-M-01',
          '双板答案多出C，请核对原卷',
        ],
      ])

      await loginAdmin(page, 'demo_admin', 'DemoAdmin#2026')
      await page.getByTestId('nav-questions').click()
      await expect(page).toHaveURL(/\/admin\/questions$/)

      // Import via UI Excel import modal
      await page.getByTestId('open-question-import-btn').click()
      await expect(page.getByTestId('question-import-modal')).toBeVisible()
      await page.getByTestId('question-import-file-input').setInputFiles(xlsxPath)
      await expect(page.getByTestId('question-import-commit-btn')).toBeEnabled()
      await page.getByTestId('question-import-commit-btn').click()
      await expect(page.getByTestId('question-import-result')).toContainText('新增 2 题')
      await page.getByRole('button', { name: '完成并返回题库' }).click()

      // Pending review banner is visible
      await expect(page.getByTestId('pending-review-banner')).toBeVisible()

      // Locate the single-choice and multiple-choice rows
      const multiRow = page.locator('tbody tr', { hasText: 'T22多选冲突测试题干' })
      const singleRow = page.locator('tbody tr', { hasText: 'T22单选测试题干' })
      await expect(multiRow).toBeVisible()
      await expect(singleRow).toBeVisible()

      const multiTestId = await multiRow.getAttribute('data-testid')
      const singleTestId = await singleRow.getAttribute('data-testid')
      const multiId = Number(multiTestId!.replace('question-row-', ''))
      const singleId = Number(singleTestId!.replace('question-row-', ''))

      // 1. Verify yellow highlight on row & note badge when note contains 「请核对」
      await expect(multiRow).toHaveAttribute('data-note-highlight', 'yellow')
      await expect(multiRow).toHaveClass(/is-note-check-highlight/)
      const rowBg = await multiRow.evaluate((el) => window.getComputedStyle(el).backgroundColor)
      expect(rowBg).toBe('rgb(254, 249, 195)')

      const noteBadge = page.getByTestId(`question-note-${multiId}`)
      await expect(noteBadge).toBeVisible()
      await expect(noteBadge).toContainText('请核对')
      const badgeBg = await noteBadge.evaluate((el) => window.getComputedStyle(el).backgroundColor)
      expect(badgeBg).toBe('rgb(253, 224, 71)')

      // 2. Verify multiple-choice question cannot be batch-approved or quick-approved in list (R-28)
      const multiCheckbox = page.getByTestId(`question-checkbox-${multiId}`)
      await expect(multiCheckbox).toBeDisabled()
      await expect(multiCheckbox).toHaveAttribute('title', '多选题须打开详情逐题审核')
      await expect(page.getByTestId(`question-quick-approve-btn-${multiId}`)).toHaveCount(0)

      // 3. Batch select-all only selects single/judge, approving single leaves multiple pending
      const singleCheckbox = page.getByTestId(`question-checkbox-${singleId}`)
      await expect(singleCheckbox).toBeEnabled()
      await page.getByTestId('select-all-batch-checkbox').check()
      await expect(singleCheckbox).toBeChecked()
      await expect(multiCheckbox).not.toBeChecked()

      await page.getByTestId('batch-approve-btn').click()
      await expect(page.getByTestId('questions-notice')).toContainText('已批量审核通过 1 道题目')

      // Multiple-choice question is still pending_review in the pending list
      await expect(page.getByTestId(`question-row-${multiId}`)).toBeVisible()
      await expect(page.getByTestId(`question-row-${multiId}`)).toContainText('待审核')

      // 4. Open detail modal for the multiple-choice question and approve it
      await page.getByTestId(`question-detail-btn-${multiId}`).click()
      const detailModal = page.getByTestId('question-detail-modal')
      await expect(detailModal).toBeVisible()
      await expect(page.getByTestId('question-detail-note')).toContainText('请核对')
      await expect(page.getByTestId('detail-approve-btn')).toBeVisible()
      await page.getByTestId('detail-approve-btn').click()

      await expect(detailModal).toHaveCount(0)
      await expect(page.getByTestId('questions-notice')).toContainText('已审核通过并启用')

      // Switch filter to active & confirm multiple-choice question is now 已启用
      await page.getByTestId('questions-status-filter').selectOption('active')
      const activeMultiRow = page.getByTestId(`question-row-${multiId}`)
      await expect(activeMultiRow).toBeVisible()
      await expect(activeMultiRow).toContainText('已启用')
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true })
    }
  })

  test('作废必须填写原因（并校验角色范围、看板与未过关名单）', async ({ page, request }) => {
    const { examId } = await seedSubmittedExamForCoach(request)

    // 1. 队长 (demo_team, 一分校/1队): sees scoped dashboard/exams, NO void button, NO full_phone export
    await loginAdmin(page, 'demo_team', 'DemoAdmin#2026')
    await expect(page.getByTestId('dashboard-page')).toBeVisible()
    await expect(page.getByTestId('dashboard-scope-badge')).toContainText('一分校')
    await expect(page.getByTestId('dashboard-scope-badge')).toContainText('1队')
    await expect(page.getByTestId('dashboard-kpi-grid')).toBeVisible()
    await expect(page.getByTestId('dashboard-updated-at')).toContainText('更新时间：')
    await expect(page.getByTestId('dashboard-by-branch-card')).toHaveCount(0)
    await expect(page.getByTestId('dashboard-by-team-card')).toHaveCount(0)

    await page.getByTestId('nav-exams').click()
    await expect(page.getByTestId('exams-full-phone-checkbox')).toHaveCount(0)
    await expect(page.getByTestId(`exam-row-${examId}`)).toBeVisible()
    await expect(page.getByTestId(`exam-row-${examId}`)).toContainText('测试甲')
    await expect(page.getByTestId(`exam-row-${examId}`)).toContainText('138****0001')

    await page.getByTestId(`exam-detail-link-${examId}`).click()
    await expect(page.getByTestId('exam-detail-page')).toBeVisible()
    await expect(page.getByTestId('exam-items-card')).toBeVisible()
    await expect(page.getByTestId('exam-events-card')).toBeVisible()
    await expect(page.getByTestId('void-exam-btn')).toHaveCount(0)
    await logoutAdmin(page)

    // 2. 分校长 (demo_branch, 一分校): sees by_branch/by_team tables, NO void button
    await loginAdmin(page, 'demo_branch', 'DemoAdmin#2026')
    await expect(page.getByTestId('dashboard-by-branch-card')).toBeVisible()
    await expect(page.getByTestId('dashboard-by-team-card')).toBeVisible()
    await page.goto(`/admin/exams/${examId}`)
    await expect(page.getByTestId('exam-detail-page')).toBeVisible()
    await expect(page.getByTestId('void-exam-btn')).toHaveCount(0)
    await logoutAdmin(page)

    // 3. 管理员 (demo_admin): verifies dashboard, unqualified, and exam void flow
    await loginAdmin(page, 'demo_admin', 'DemoAdmin#2026')
    await expect(page.getByTestId('dashboard-by-branch-card')).toBeVisible()
    await expect(page.getByTestId('dashboard-by-team-card')).toBeVisible()

    // Check Unqualified page requires selecting a course first
    await page.getByTestId('nav-unqualified').click()
    await expect(page.getByTestId('unqualified-select-course-prompt')).toBeVisible()
    await expect(page.getByTestId('unqualified-full-phone-checkbox')).toBeVisible()
    await page.getByTestId('unqualified-course-select').selectOption({ label: '演示课' })
    await expect(page.getByTestId('unqualified-table')).toBeVisible()

    // Navigate to exams list -> detail -> void modal
    await page.getByTestId('nav-exams').click()
    await expect(page.getByTestId('exams-full-phone-checkbox')).toBeVisible()
    await page.getByTestId(`exam-detail-link-${examId}`).click()
    await expect(page.getByTestId('exam-detail-page')).toBeVisible()

    // Open void modal
    await page.getByTestId('void-exam-btn').click()
    const voidModal = page.getByTestId('void-exam-modal')
    await expect(voidModal).toBeVisible()

    // Empty reason must be blocked with 「请填写作废原因」
    await page.getByTestId('void-confirm-btn').click()
    await expect(page.getByTestId('void-reason-error')).toBeVisible()
    await expect(page.getByTestId('void-reason-error')).toHaveText('请填写作废原因')
    await expect(voidModal).toBeVisible()

    // Whitespace-only reason must also be blocked with 「请填写作废原因」
    await page.getByTestId('void-reason-input').fill('   \t  \n ')
    await page.getByTestId('void-confirm-btn').click()
    await expect(page.getByTestId('void-reason-error')).toHaveText('请填写作废原因')
    await expect(voidModal).toBeVisible()

    // Valid reason succeeds
    const reasonText = '接听雪场紧急调度电话导致误判切屏'
    await page.getByTestId('void-reason-input').fill(reasonText)
    await page.getByTestId('void-confirm-btn').click()

    await expect(voidModal).toHaveCount(0)
    await expect(page.getByTestId('exam-detail-notice')).toContainText('已成功作废')
    await expect(page.getByTestId('exam-status-badge')).toHaveText('已作废')
    await expect(page.getByTestId('exam-voided-banner')).toBeVisible()
    await expect(page.getByTestId('exam-voided-reason')).toHaveText(reasonText)
    await expect(page.getByTestId('void-exam-btn')).toHaveCount(0)

    // Return to exams list -> verify voided badge & strikethrough styling
    await page.getByRole('link', { name: /返回成绩明细列表/ }).click()
    const voidedRow = page.getByTestId(`exam-row-${examId}`)
    await expect(voidedRow).toBeVisible()
    await expect(voidedRow).toHaveAttribute('data-voided', 'true')
    await expect(voidedRow).toHaveClass(/is-voided-row/)
    await expect(voidedRow).toContainText('已作废')
    const strikeStyle = await voidedRow
      .locator('td')
      .first()
      .evaluate((el) => window.getComputedStyle(el).textDecorationLine)
    expect(strikeStyle).toContain('line-through')
  })
})
