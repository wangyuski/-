import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { expect, test, type APIRequestContext, type Page } from '@playwright/test'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const REPO_ROOT = path.resolve(__dirname, '../..')
const API_DIR = path.resolve(REPO_ROOT, 'api')
const PYTHON_BIN = path.resolve(API_DIR, '.venv/bin/python')

const API_BASE = 'http://127.0.0.1:8000'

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
}

async function uploadTranscodeAndPublishShortVideo(
  request: APIRequestContext,
  title = '演示防拖拽短片',
): Promise<{ materialId: number; courseId: number }> {
  // 1. Admin login
  const loginRes = await request.post(`${API_BASE}/api/auth/admin/login`, {
    headers: { 'X-Requested-With': 'wanlong' },
    data: { username: 'demo_admin', password: 'DemoAdmin#2026' },
  })
  expect(loginRes.status()).toBe(200)

  // 2. Locate demo course and its first category
  const coursesRes = await request.get(`${API_BASE}/api/admin/courses`)
  expect(coursesRes.status()).toBe(200)
  const coursesJson = (await coursesRes.json()) as { items: Array<{ id: number; name: string }> }
  const demoCourse = coursesJson.items.find((c) => c.name === '演示课')
  expect(demoCourse).toBeTruthy()
  const courseId = demoCourse!.id

  const catsRes = await request.get(`${API_BASE}/api/admin/courses/${courseId}/categories`)
  expect(catsRes.status()).toBe(200)
  const catsJson = (await catsRes.json()) as { items: Array<{ id: number; name: string }> }
  expect(catsJson.items.length).toBeGreaterThan(0)
  const categoryId = catsJson.items[0]!.id

  // 3. Generate a 20s valid MP4 with video + audio tracks via ffmpeg
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wl-t19-'))
  const mp4Path = path.join(tmpDir, 'short.mp4')
  try {
    execFileSync(
      'ffmpeg',
      [
        '-y',
        '-f',
        'lavfi',
        '-i',
        'testsrc=duration=20:size=640x360:rate=25',
        '-f',
        'lavfi',
        '-i',
        'sine=frequency=440:duration=20',
        '-c:v',
        'libx264',
        '-preset',
        'ultrafast',
        '-pix_fmt',
        'yuv420p',
        '-c:a',
        'aac',
        '-shortest',
        mp4Path,
      ],
      { stdio: 'pipe' },
    )

    const videoBytes = fs.readFileSync(mp4Path)

    // 4. Create chunked upload task
    const createRes = await request.post(`${API_BASE}/api/admin/uploads`, {
      headers: { 'X-Requested-With': 'wanlong' },
      data: {
        course_id: courseId,
        category_id: categoryId,
        title,
        filename: 'short.mp4',
        size_bytes: videoBytes.length,
      },
    })
    expect(createRes.status()).toBe(201)
    const uploadTask = (await createRes.json()) as { id: string; chunk_size: number }

    // 5. Upload all chunks
    const totalChunks = Math.ceil(videoBytes.length / uploadTask.chunk_size)
    for (let i = 0; i < totalChunks; i++) {
      const start = i * uploadTask.chunk_size
      const end = Math.min(videoBytes.length, start + uploadTask.chunk_size)
      const chunk = videoBytes.subarray(start, end)
      const chunkRes = await request.put(
        `${API_BASE}/api/admin/uploads/${uploadTask.id}/chunks/${i}`,
        {
          headers: {
            'X-Requested-With': 'wanlong',
            'Content-Type': 'application/octet-stream',
          },
          data: chunk,
        },
      )
      expect(chunkRes.status()).toBe(200)
    }

    // 6. Complete upload -> queued material
    const completeRes = await request.post(
      `${API_BASE}/api/admin/uploads/${uploadTask.id}/complete`,
      {
        headers: { 'X-Requested-With': 'wanlong' },
      },
    )
    expect(completeRes.status()).toBe(200)
    const completeJson = (await completeRes.json()) as { material_id: number; duration_sec: number }
    const materialId = completeJson.material_id

    // 7. Transcode once via worker.transcode
    execFileSync(PYTHON_BIN, ['-m', 'worker.transcode', '--once'], {
      cwd: API_DIR,
      env: {
        ...process.env,
        PYTHONPATH: REPO_ROOT,
      },
      stdio: 'pipe',
    })

    // 8. Publish transcoded video material
    const pubRes = await request.post(
      `${API_BASE}/api/admin/materials/${materialId}/publish`,
      {
        headers: { 'X-Requested-With': 'wanlong' },
      },
    )
    expect(pubRes.status()).toBe(200)

    return { materialId, courseId }
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true })
  }
}

test.describe('教练端学习流程 (T-19)', () => {
  test.beforeEach(() => {
    resetDemoDatabase()
  })

  test('首次登录强制改 PIN，且本地存储不含手机号与 PIN', async ({ page }) => {
    // 测试丙 (13800000003 / 135790) has pin_must_change=True
    await loginCoach(page, '13800000003', '测试丙', '135790')

    // Must be forced to /pin with no back button
    await expect(page).toHaveURL(/\/pin$/)
    await expect(page.getByText('首次登录必须修改初始 PIN')).toBeVisible()
    await expect(page.locator('.topbar-back')).toHaveCount(0)

    // Attempting to navigate directly to /courses must bounce back to /pin
    await page.goto('/courses')
    await expect(page).toHaveURL(/\/pin$/)

    // Weak PIN rejected client-side (R-02)
    await page.locator('#old-pin').fill('135790')
    await page.locator('#new-pin').fill('123456')
    await page.locator('#confirm-pin').fill('123456')
    await page.getByRole('button', { name: '确认修改 PIN' }).click()
    await expect(page.getByRole('alert')).toContainText('123456')

    // Valid new PIN succeeds and enters course list
    await page.locator('#new-pin').fill('357913')
    await page.locator('#confirm-pin').fill('357913')
    await page.getByRole('button', { name: '确认修改 PIN' }).click()

    await expect(page).toHaveURL(/\/courses$/)
    await expect(page.getByText('演示课')).toBeVisible()

    // Verify neither localStorage nor sessionStorage contains phone or PIN
    const storageDump = await page.evaluate(() => ({
      local: JSON.stringify(window.localStorage),
      session: JSON.stringify(window.sessionStorage),
      cookies: document.cookie,
    }))
    for (const secret of ['13800000003', '135790', '357913']) {
      expect(storageDump.local).not.toContain(secret)
      expect(storageDump.session).not.toContain(secret)
      expect(storageDump.cookies).not.toContain(secret)
    }
  })

  test('看完两份演示图文后考试按钮变为可用', async ({ page }) => {
    await loginCoach(page, '13800000001', '测试甲', '246810')
    await expect(page).toHaveURL(/\/courses$/)

    // Enter 演示课
    await page.getByRole('button', { name: /演示课/ }).click()
    await expect(page).toHaveURL(/\/courses\/\d+$/)

    // Exam button initially disabled showing 2 materials remaining
    const examBtn = page.getByTestId('exam-action-btn')
    await expect(examBtn).toBeDisabled()
    await expect(examBtn).toContainText('还有 2 份资料未看完')

    // Read material 1: 教学理论基础要点 (min_stay_sec=1)
    await page.getByRole('button', { name: /教学理论基础要点/ }).click()
    await expect(page).toHaveURL(/\/materials\/\d+/)
    await expect(page.getByTestId('material-completed')).toBeVisible({ timeout: 10_000 })
    await expect(page.getByTestId('material-completed')).toContainText('本节已完成')

    // Navigate directly to next material via 「下一节」 button
    await page.getByRole('button', { name: /下一节：雪场教学安全规范/ }).click()
    await expect(page.getByTestId('material-completed')).toBeVisible({ timeout: 10_000 })
    await expect(page.getByTestId('material-completed')).toContainText('本节已完成')

    // Return to course detail -> exam button is now enabled!
    await page.getByRole('button', { name: '返回课程' }).first().click()
    await expect(page).toHaveURL(/\/courses\/\d+$/)
    await expect(examBtn).toBeEnabled()
    await expect(examBtn).toHaveText('开始考试')
  })

  test('第二处登录后第一处弹出提示', async ({ browser }) => {
    const ctx1 = await browser.newContext({ viewport: { width: 390, height: 844 } })
    const ctx2 = await browser.newContext({ viewport: { width: 390, height: 844 } })

    try {
      const page1 = await ctx1.newPage()
      const page2 = await ctx2.newPage()

      // Device 1 logs in as 测试甲
      await loginCoach(page1, '13800000001', '测试甲', '246810')
      await expect(page1).toHaveURL(/\/courses$/)
      await expect(page1.getByText('演示课')).toBeVisible()

      // Device 2 logs in as the same coach -> replaces Device 1 session (R-06)
      await loginCoach(page2, '13800000001', '测试甲', '246810')
      await expect(page2).toHaveURL(/\/courses$/)

      // Device 1 performs an action (opens course detail) -> triggers 401 SESSION_REPLACED modal
      await page1.getByRole('button', { name: /演示课/ }).click()
      const modal = page1.getByTestId('session-replaced-modal')
      await expect(modal).toBeVisible()
      await expect(modal).toContainText('你的账号已在其他设备登录')

      // Clicking confirm returns Device 1 to login page
      await page1.getByTestId('session-replaced-confirm').click()
      await expect(page1).toHaveURL(/\/login$/)
    } finally {
      await ctx1.close()
      await ctx2.close()
    }
  })

  test('拖动超过已看位置会弹回并提示请先看完前面的内容', async ({ page, request }) => {
    const { materialId } = await uploadTranscodeAndPublishShortVideo(request)

    await loginCoach(page, '13800000001', '测试甲', '246810')
    await expect(page).toHaveURL(/\/courses$/)

    // Open the published transcoded video directly via course list -> course detail -> video item
    await page.getByRole('button', { name: /演示课/ }).click()
    await page.getByRole('button', { name: /演示防拖拽短片/ }).click()
    await expect(page).toHaveURL(new RegExp(`/materials/${materialId}`))

    // Wait for HLS stream + AES-128 key decrypt + video metadata ready
    const video = page.locator('video')
    await expect(video).toBeVisible()
    await expect(video).toHaveAttribute('playsinline', '')

    await page.waitForFunction(
      () => {
        const el = document.querySelector('video')
        return Boolean(el && el.readyState >= 1 && Number.isFinite(el.duration) && el.duration >= 15)
      },
      undefined,
      { timeout: 20_000 },
    )

    // Start muted playback briefly to establish initial playback
    await page.evaluate(async () => {
      const el = document.querySelector('video') as HTMLVideoElement
      el.muted = true
      try {
        await el.play()
      } catch {
        // Headless fallback if autoplay paused
      }
    })
    await page.waitForTimeout(1000)

    // Attempt to seek far ahead near end of video (beyond max_pos_sec + 1)
    const afterSeek = await page.evaluate(async () => {
      const el = document.querySelector('video') as HTMLVideoElement
      const target = Math.max(12, el.duration - 2)
      el.currentTime = target
      await new Promise((r) => setTimeout(r, 400))
      return {
        attempted: target,
        currentTime: el.currentTime,
        duration: el.duration,
      }
    })

    expect(afterSeek.attempted).toBeGreaterThanOrEqual(12)
    expect(afterSeek.currentTime).toBeLessThan(5)

    // Must display exact Chinese prompt from pages.md §2.1
    const toast = page.getByTestId('player-toast')
    await expect(toast).toBeVisible()
    await expect(toast).toContainText('请先看完前面的内容')

    // Also verify playbackRate speedup is forced back to 1 (R-22 / pages.md §2.1)
    const rateAfterAttempt = await page.evaluate(async () => {
      const el = document.querySelector('video') as HTMLVideoElement
      el.playbackRate = 2
      await new Promise((r) => setTimeout(r, 200))
      return el.playbackRate
    })
    expect(rateAfterAttempt).toBe(1)
  })
})
