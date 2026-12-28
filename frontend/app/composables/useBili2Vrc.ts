import type { VideoFormat, VideoMeta } from './useFormatUtils'
import {
  DEFAULT_CODEC_FAMILY,
  isHdrRange,
  normalizeCodecFamily,
  pickDefaultCodecFamily,
  sortCodecFamilies,
  writePreferredCodecFamily,
} from './useFormatUtils'
import {
  ENCODE_CRF_CONFIG,
  CRF_RANGE_LABELS,
  clampEncodeCrf,
  defaultEncodeCrfByCodec,
  normalizeOutputCodecKey,
} from './useEncodeCrf'

const FORMAT_PAGE_SIZE = 4
const CAPTION_LANG_PREFERENCE = ['zh-Hant', 'zh-TW', 'zh-Hans', 'zh-CN', 'zh', 'en']
const CAPTION_FONT_KEY = 'bili2vrchat_caption_font'

type CaptionFontPrefs = { hant: string, hans: string, other: string }

function captionFontGroup(lang: string): keyof CaptionFontPrefs {
  const code = lang.toLowerCase()
  if (code === 'zh-tw' || code === 'zh-hk' || code === 'zh-mo' || code.startsWith('zh-hant')) return 'hant'
  if (code === 'zh-cn' || code === 'zh-sg' || code.startsWith('zh-hans')) return 'hans'
  return 'other'
}

function readCaptionFontPrefs(): CaptionFontPrefs {
  const empty = { hant: '', hans: '', other: '' }
  if (!import.meta.client) return empty
  const raw = localStorage.getItem(CAPTION_FONT_KEY)
  if (!raw) return empty
  if (!raw.startsWith('{')) return { hant: raw, hans: raw, other: raw }
  try {
    const parsed = JSON.parse(raw) as Partial<CaptionFontPrefs>
    return {
      hant: typeof parsed.hant === 'string' ? parsed.hant : '',
      hans: typeof parsed.hans === 'string' ? parsed.hans : '',
      other: typeof parsed.other === 'string' ? parsed.other : '',
    }
  } catch {
    return empty
  }
}

export interface CaptionTrack {
  lang: string
  name: string
  automatic?: boolean
}

type ProcessEvent = {
  type: string
  job_id?: string
  step?: string
  message?: string
  url?: string
  queue_count?: number
  queue_max?: number
  queue_position?: number
}

type QueueStatusResponse = {
  active: boolean
  queued_count: number
  total_count: number
  max_queue: number
  available_slots: number
}

export function useBili2Vrc() {
  const cookieStore = useCookieStore()

  const urlInput = ref('')
  const keyPhrase = ref('')
  const ttl = ref(3600)
  const playbackSpeed = ref(1)
  const bitrateKbps = ref(3000)
  const sourceBitrateKbps = ref<number | null>(null)
  const encodeQuality = ref('balanced')
  const encodeMode = ref('vbr')
  const encodeCrfByCodec = ref(defaultEncodeCrfByCodec())
  type OutputMode = 'original' | 'av1' | 'h264'
  const outputMode = ref<OutputMode>('original')
  const outputModeOptions: { value: OutputMode; label: string }[] = [
    { value: 'original', label: '保留原始' },
    { value: 'av1', label: 'AV1' },
    { value: 'h264', label: 'H264' },
  ]
  const compatMode = computed(() => outputMode.value === 'h264')
  const effectiveOutputCodec = computed(() => {
    if (outputMode.value === 'original') return 'h264'
    return outputMode.value
  })
  const tonemapHdr = ref(false)
  const tonemapHdrHint = '將所選 HDR 轉成 SDR（需重編碼）'
  const embedCaptions = ref(false)
  const embedCaptionsHint = '燒進畫面，播放時無法關閉。會重新編碼，不再保留原始編碼'
  const captionTracks = ref<CaptionTrack[]>([])
  const captionLang = ref('')
  const captionFonts = ref<{ filename: string, family: string }[]>([])
  const captionFont = ref('')
  const captionKtv = ref(false)
  const captionFontPrefs = ref<CaptionFontPrefs>(readCaptionFontPrefs())

  async function loadCaptionFonts() {
    try {
      const response = await fetch('/api/caption-fonts')
      if (!response.ok) return
      const data = await response.json() as { fonts?: { filename: string, family: string }[] }
      captionFonts.value = Array.isArray(data.fonts) ? data.fonts : []
      if (captionFont.value && !captionFonts.value.some(font => font.filename === captionFont.value)) {
        captionFont.value = ''
      }
    } catch {
      captionFonts.value = []
    }
  }

  watch(captionLang, (lang) => {
    if (!lang) return
    const filename = captionFontPrefs.value[captionFontGroup(lang)]
    if (captionFont.value !== filename) captionFont.value = filename
  })

  watch(captionFont, (filename) => {
    if (!import.meta.client || !captionLang.value) return
    const group = captionFontGroup(captionLang.value)
    captionFontPrefs.value = { ...captionFontPrefs.value, [group]: filename }
    localStorage.setItem(CAPTION_FONT_KEY, JSON.stringify(captionFontPrefs.value))
  })
  const tonemapAlgorithm = ref('mobius')
  const tonemapAlgorithmOptions = [
    { value: 'mobius', label: 'Mobius（預設）' },
    { value: 'bt.2390', label: 'BT.2390' },
    { value: 'hable', label: 'Hable' },
  ]
  const tonemapAlgorithmHint = '僅開啟 HDR→SDR 時套用（libplacebo）'
  const originalModeDisabled = computed(
    () => playbackSpeedForcesReencode.value || tonemapHdr.value || embedCaptions.value,
  )
  const showAdvancedEncoding = computed(() => outputMode.value !== 'original')
  const outputModeHint = computed(() => {
    if (outputMode.value === 'original') {
      if (tonemapHdr.value) {
        return 'HDR→SDR 需重編碼，無法保留原始編碼'
      }
      if (embedCaptions.value) {
        return '嵌入字幕需重編碼，無法保留原始編碼'
      }
      return originalModeDisabled.value
        ? '非原速時無法保留原始編碼，已自動改為 AV1'
        : '僅套用 faststart，不重新編碼（最快）'
    }
    if (outputMode.value === 'av1') {
      const speedNote = playbackSpeedForcesReencode.value ? '；倍速時已自動切換' : ''
      return `重新編碼為 AV1，檔案較小；NVIDIA 40 系等支援硬體編碼${speedNote}`
    }
    return '重新編碼為 H.264 Main Profile，修復 VRChat 固定時間點撕裂問題'
  })

  function setOutputMode(mode: OutputMode) {
    if (mode === 'original' && originalModeDisabled.value) return
    outputMode.value = mode
  }
  const encodeCrfConfig = computed(
    () => ENCODE_CRF_CONFIG[normalizeOutputCodecKey(effectiveOutputCodec.value)],
  )
  const encodeCrf = computed({
    get() {
      const key = normalizeOutputCodecKey(effectiveOutputCodec.value)
      return encodeCrfByCodec.value[key]
    },
    set(value: number) {
      const key = normalizeOutputCodecKey(effectiveOutputCodec.value)
      encodeCrfByCodec.value[key] = clampEncodeCrf(key, value)
    },
  })
  const encodeCrfLabel = computed(() => {
    const key = normalizeOutputCodecKey(effectiveOutputCodec.value)
    if (key === 'av1') return 'CRF（AV1）'
    return 'CRF（品質）'
  })
  const vbrBitratePresets = [1500, 2000, 3000, 4000, 5000, 8000]
  const cbrBitratePresets = [2000, 4000, 5000, 6000, 8000, 10000]
  const encodeModeOptions = [
    { value: 'vbr', label: 'VBR（品質 + 碼率上限）' },
    { value: 'cbr', label: 'CBR（固定碼率）' },
  ]
  const bitrateFieldLabel = computed(() =>
    encodeMode.value === 'cbr' ? '目標碼率（重新編碼時）' : '碼率上限（重新編碼時）',
  )
  const usingSourceBitrate = computed(() => {
    const source = sourceBitrateKbps.value
    return source != null && Number(bitrateKbps.value) === source
  })
  // 僅「原始」碼率才 × 倍速；自訂 CBR/VBR 預設維持選取值
  const scaleBitrateWithSpeed = computed(() => usingSourceBitrate.value)
  const bitrateFieldHint = computed(() => {
    if (usingSourceBitrate.value) {
      return encodeMode.value === 'cbr'
        ? '原片 CBR；倍速時會自動 × 倍速調整目標碼率'
        : '原片 VBR 上限；倍速時會自動 × 倍速調整碼率上限'
    }
    if (encodeMode.value === 'cbr') {
      return '固定碼率；自訂預設不隨倍速調整碼率'
    }
    return '以品質為主並遵守碼率上限；自訂預設不隨倍速調整'
  })
  const bitrateSelectOptions = computed(() => {
    const source = sourceBitrateKbps.value
    const presets = (encodeMode.value === 'cbr' ? cbrBitratePresets : vbrBitratePresets)
      .filter((kbps) => kbps !== source)
    return { source, presets }
  })

  const bitrateCeilingKbps = computed(() => {
    const base = Number(bitrateKbps.value) || 3000
    const speed = Number(playbackSpeed.value) || 1
    if (!scaleBitrateWithSpeed.value || Math.abs(speed - 1) < 1e-6) {
      return Math.round(base)
    }
    return Math.max(500, Math.min(50000, Math.round(base * speed)))
  })

  const playbackSpeedForcesReencode = computed(
    () => Math.abs(Number(playbackSpeed.value) - 1) > 1e-6,
  )
  const playbackSpeedReencodeWarning = computed(() =>
    playbackSpeedForcesReencode.value
      ? '非原速：將強制重新編碼影片，無法保留原始編碼'
      : '變更為非 1.0x 會強制重新編碼影片',
  )

  function syncOutputModeForPlaybackConditions() {
    if (tonemapHdr.value || playbackSpeedForcesReencode.value || embedCaptions.value) {
      outputMode.value = 'av1'
    } else {
      outputMode.value = 'original'
    }
  }

  watch(playbackSpeed, syncOutputModeForPlaybackConditions)

  watch(tonemapHdr, syncOutputModeForPlaybackConditions)

  watch(embedCaptions, syncOutputModeForPlaybackConditions)

  watch(encodeMode, (mode) => {
    const source = sourceBitrateKbps.value
    const current = Number(bitrateKbps.value)
    if (source != null && current === source) return
    const presets = mode === 'cbr' ? cbrBitratePresets : vbrBitratePresets
    if (!presets.includes(current)) {
      bitrateKbps.value = presets.includes(4000) ? 4000 : (presets[0] ?? 3000)
    }
  })

  const allFormats = ref<VideoFormat[]>([])
  const filteredFormats = ref<VideoFormat[]>([])
  const formatPage = ref(0)
  const selectedFormat = ref<VideoFormat | null>(null)
  const selectedIdx = ref(-1)
  const selectedIsHdr = computed(() => isHdrRange(selectedFormat.value?.dynamic_range))
  const codecFamilies = ref<string[]>([])
  const codecFamily = ref(DEFAULT_CODEC_FAMILY)

  watch(selectedIsHdr, (isHdr) => {
    if (!isHdr) tonemapHdr.value = false
  })

  const videoMeta = ref<VideoMeta | null>(null)
  const showVideoMeta = ref(false)
  const fmtTableMessage = ref('請先輸入網址並點擊「獲取格式」')
  const fmtTableError = ref(false)
  const fmtCountShown = ref(0)
  const fmtCountTotal = ref(0)

  const fetchLoading = ref(false)
  const processLoading = ref(false)
  const activeJobId = ref<string | null>(null)
  const statusDotClass = ref('spin')
  const statusMsg = ref('等待中...')
  const statusBarMsg = ref('就緒')
  const showStatusBox = ref(false)
  const showProgressBar = ref(false)
  const showResultBox = ref(false)
  const resultUrl = ref('')
  const copyBtnText = ref('複製')
  const previewSpeed = ref(1)
  const hwEncoderLabel = ref('編碼器：偵測中...')

  const selInfoText = ref('尚未選擇格式')
  const showCancelBtn = ref(false)
  const cancelBtnDisabled = ref(false)

  const queueCount = ref(0)
  const queueMax = ref(5)
  const queueAvailableSlots = ref(5)

  let queuePollTimer: ReturnType<typeof setInterval> | null = null

  function applyQueueStatus(data: Partial<QueueStatusResponse>) {
    if (typeof data.total_count === 'number') queueCount.value = data.total_count
    if (typeof data.max_queue === 'number') queueMax.value = data.max_queue
    if (typeof data.available_slots === 'number') {
      queueAvailableSlots.value = data.available_slots
    }
  }

  function applyQueueFromEvent(event: ProcessEvent) {
    if (typeof event.queue_count === 'number') queueCount.value = event.queue_count
    if (typeof event.queue_max === 'number') queueMax.value = event.queue_max
  }

  async function fetchQueueStatus() {
    try {
      const response = await fetch('/api/queue-status')
      if (!response.ok) return
      applyQueueStatus(await response.json() as QueueStatusResponse)
    } catch {
      /* ignore poll errors */
    }
  }

  const queueLabel = computed(() => {
    if (queueCount.value <= 0) return ''
    return `佇列 ${queueCount.value}/${queueMax.value}`
  })

  const queueFull = computed(() => queueAvailableSlots.value <= 0)

  onMounted(() => {
    fetchQueueStatus()
    queuePollTimer = setInterval(fetchQueueStatus, 10000)
  })

  onUnmounted(() => {
    if (queuePollTimer) clearInterval(queuePollTimer)
  })

  const fmtCountLabel = computed(() => {
    if (!fmtCountShown.value) return ''
    return `${fmtCountShown.value} 個`
  })

  const formatPageCount = computed(() => {
    const total = filteredFormats.value.length
    if (total <= 0) return 1
    return Math.ceil(total / FORMAT_PAGE_SIZE)
  })
  const formatPageStart = computed(() => formatPage.value * FORMAT_PAGE_SIZE)
  const pagedFormats = computed(() =>
    filteredFormats.value.slice(
      formatPageStart.value,
      formatPageStart.value + FORMAT_PAGE_SIZE,
    ),
  )
  const showFormatPager = computed(() => filteredFormats.value.length > FORMAT_PAGE_SIZE)

  function setFormatPage(page: number) {
    const lastPage = formatPageCount.value - 1
    formatPage.value = Math.max(0, Math.min(page, lastPage))
  }

  const retroFmtCountLabel = computed(() => {
    if (!fmtCountShown.value && !fmtCountTotal.value) return ''
    if (fmtCountShown.value === fmtCountTotal.value) {
      return `共 ${fmtCountShown.value} 個`
    }
    return `${fmtCountShown.value} / ${fmtCountTotal.value} 個`
  })

  const cookiePanelText = computed(() => {
    const status = cookieStore.cookieStatus.value
    return status.bilibili || status.youtube ? 'Cookie: 已設定 ✓' : 'Cookie: 未設定 ✗'
  })

  function onUrlInput(value: string | undefined) {
    const normalized = value ?? ''
    urlInput.value = normalized
    cookieStore.updateCookieWarningForUrl(normalized)
  }

  async function loadHwaccelStatus() {
    try {
      const response = await fetch(
        `/api/hwaccel-status?codec=${encodeURIComponent(effectiveOutputCodec.value)}`,
      )
      const data = await response.json()
      const note = typeof data.note === 'string' && data.note ? ` — ${data.note}` : ''
      const codecLabel = typeof data.output_codec_label === 'string' && data.output_codec_label
        ? data.output_codec_label
        : effectiveOutputCodec.value.toUpperCase()
      if (data.fallback) {
        hwEncoderLabel.value = `輸出 ${codecLabel} · ${data.label}${note}`
      } else {
        const decode = Array.isArray(data.decode_hwaccel)
          ? data.decode_hwaccel.filter((part: string) => part !== '-hwaccel').join('/')
          : ''
        const decodeHint = decode ? ` · 解碼 ${decode}` : ''
        hwEncoderLabel.value = `輸出 ${codecLabel} · ${data.label}${decodeHint}${note}`
      }
    } catch {
      hwEncoderLabel.value = '編碼器：未知'
    }
  }

  watch(outputMode, () => {
    loadHwaccelStatus()
  })

  function resetFormatTable(message: string, isError = false) {
    allFormats.value = []
    filteredFormats.value = []
    selectedFormat.value = null
    selectedIdx.value = -1
    codecFamilies.value = []
    codecFamily.value = DEFAULT_CODEC_FAMILY
    sourceBitrateKbps.value = null
    bitrateKbps.value = 3000
    fmtTableMessage.value = message
    fmtTableError.value = isError
    fmtCountShown.value = 0
    fmtCountTotal.value = 0
    formatPage.value = 0
    selInfoText.value = '尚未選擇格式'
    captionTracks.value = []
    captionLang.value = ''
    embedCaptions.value = false
  }

  function pickCaptionLang(tracks: CaptionTrack[]): string {
    const codes = tracks.map((track) => track.lang)
    for (const preferred of CAPTION_LANG_PREFERENCE) {
      const exact = codes.find((code) => code.toLowerCase() === preferred.toLowerCase())
      if (exact) return exact
    }
    const chinese = codes.find((code) => code.toLowerCase().startsWith('zh'))
    return chinese || codes[0] || ''
  }

  function captionTrackLabel(track: CaptionTrack): string {
    const name = track.name && track.name !== track.lang ? `${track.name} (${track.lang})` : track.lang
    return track.automatic ? `${name}（自動產生）` : name
  }

  function applySourceBitrate(format: VideoFormat) {
    const raw = Number(format.bitrate_kbps)
    if (!Number.isFinite(raw) || raw < 1) {
      sourceBitrateKbps.value = null
      return
    }
    const kbps = Math.max(500, Math.min(50000, Math.round(raw)))
    sourceBitrateKbps.value = kbps
    bitrateKbps.value = kbps
  }

  function applyVideoMeta(data: VideoMeta & { formats?: VideoFormat[] }) {
    const title = (data.title || '').trim()
    if (!title && !data.thumbnail) {
      showVideoMeta.value = false
      videoMeta.value = null
      return
    }
    videoMeta.value = {
      title: title || '（無標題）',
      thumbnail: data.thumbnail,
      uploader: data.uploader,
      duration_formatted: data.duration_formatted,
    }
    showVideoMeta.value = true
  }

  function populateCodecFilter(formats: VideoFormat[]) {
    const families = sortCodecFamilies(
      [...new Set(formats.map((format) => normalizeCodecFamily(format.codec)))],
    )
    codecFamilies.value = families
    codecFamily.value = pickDefaultCodecFamily(families)
  }

  function applyCodecFilter() {
    const filtered = allFormats.value.filter(
      (format) => normalizeCodecFamily(format.codec) === codecFamily.value,
    )
    filteredFormats.value = filtered
    fmtCountShown.value = filtered.length
    fmtCountTotal.value = allFormats.value.length
    formatPage.value = 0

    if (!filtered.length) {
      fmtTableMessage.value = '此編碼無可用格式'
      fmtTableError.value = false
      selectedFormat.value = null
      selectedIdx.value = -1
      selInfoText.value = '尚未選擇格式'
      return
    }

    fmtTableMessage.value = ''
    selectFormat(0)
  }

  function setCodecFamily(family: string) {
    const key = String(family || '').trim().toLowerCase()
    if (!key) return
    codecFamily.value = key
    writePreferredCodecFamily(key)
    applyCodecFilter()
  }

  function selectFormat(index: number) {
    const format = filteredFormats.value[index]
    if (!format) return
    selectedIdx.value = index
    selectedFormat.value = format
    applySourceBitrate(format)
    const fps = format.fps ? `${format.fps.toFixed(3)} fps` : ''
    const bitrate = sourceBitrateKbps.value ? `  ${sourceBitrateKbps.value} kbps` : ''
    selInfoText.value = `已選擇: ${format.resolution}  ${format.codec}  ${fps}${bitrate}`
    statusBarMsg.value = `已選取格式：${format.resolution} ${format.codec} ${fps}${bitrate}`
  }

  async function fetchFormats(retro = false) {
    const url = urlInput.value.trim()
    if (!url) return

    fetchLoading.value = true
    resetFormatTable(
      retro ? '正在連線至 B 站伺服器，請稍候...' : '取得格式中，請稍候...',
    )
    showVideoMeta.value = false
    videoMeta.value = null
  if (retro) statusBarMsg.value = '正在取得格式列表...'

    try {
      const response = await fetch('/api/fetch-formats', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(cookieStore.buildRequestBody(url)),
      })
      const data = await response.json()

      if (data.error) {
        resetFormatTable(
          retro ? `錯誤：${data.error}` : data.error,
          true,
        )
        if (retro) statusBarMsg.value = '錯誤：取得格式失敗'
        return
      }

      applyVideoMeta(data)
      captionTracks.value = Array.isArray(data.captions) ? data.captions : []
      captionLang.value = pickCaptionLang(captionTracks.value)
      if (!captionTracks.value.length) embedCaptions.value = false
      if (captionTracks.value.length) loadCaptionFonts()
      const formats = data.formats || []
      if (!formats.length) {
        resetFormatTable('未找到可用格式')
        return
      }

      allFormats.value = formats
      populateCodecFilter(formats)
      applyCodecFilter()
      cookieStore.updateCookieWarningForUrl(url)
      if (retro) statusBarMsg.value = '就緒'
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error)
      resetFormatTable(
        retro ? `網路錯誤：${message}` : `網路錯誤：${message}`,
        true,
      )
      if (retro) statusBarMsg.value = '網路連線錯誤'
    } finally {
      fetchLoading.value = false
    }
  }

  function setStatus(dotClass: string, message: string) {
    statusDotClass.value = dotClass
    statusMsg.value = message
  }

  function handleProcessEvent(event: ProcessEvent, retro = false) {
    if (event.type === 'started') {
      activeJobId.value = event.job_id || null
      showCancelBtn.value = true
      cancelBtnDisabled.value = false
      applyQueueFromEvent(event)
    } else if (event.type === 'status') {
      applyQueueFromEvent(event)
      if (cancelBtnDisabled.value) return
      const dotClass = event.step === 'done' ? 'done' : 'spin'
      setStatus(dotClass, event.message || '')
      if (retro) statusBarMsg.value = event.message || ''
    } else if (event.type === 'error') {
      activeJobId.value = null
      showCancelBtn.value = false
      showProgressBar.value = false
      setStatus('error', retro ? `❌ 錯誤：${event.message}` : `❌ ${event.message}`)
      if (retro) statusBarMsg.value = `錯誤：${event.message}`
      fetchQueueStatus()
    } else if (event.type === 'result') {
      activeJobId.value = null
      showCancelBtn.value = false
      showProgressBar.value = false
      if (retro) {
        setStatus(`✅ ${event.url}`, event.url || '')
        statusBarMsg.value = '上傳完成'
      } else {
        setStatus('done', '完成')
      }
      showResult(event.url || '', retro)
      fetchQueueStatus()
    }
  }

  async function parseSseResponse(response: Response, retro = false) {
    const reader = response.body!.getReader()
    const decoder = new TextDecoder()
    let buffer = ''

    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      const lines = buffer.split('\n')
      buffer = lines.pop() || ''

      for (const line of lines) {
        if (!line.startsWith('data: ')) continue
        try {
          const event = JSON.parse(line.slice(6)) as ProcessEvent
          handleProcessEvent(event, retro)
        } catch {
          /* skip malformed SSE line */
        }
      }
    }
  }

  async function startProcess(retro = false) {
    if (!selectedFormat.value) return

    const url = urlInput.value.trim()
    showResultBox.value = false
    showStatusBox.value = true
    showProgressBar.value = retro
    setStatus('spin', retro ? '初始化...' : '準備下載...')
    if (retro) statusBarMsg.value = '正在下載影片，請勿關閉此視窗...'

    processLoading.value = true
    fetchLoading.value = true
    activeJobId.value = null
    showCancelBtn.value = false
    cancelBtnDisabled.value = false

    try {
      const response = await fetch('/api/process', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(
          cookieStore.buildRequestBody(url, {
            format_id: selectedFormat.value.format_id,
            key_phrase: keyPhrase.value.trim(),
            ttl: Number(ttl.value),
            compat_mode: Boolean(compatMode.value),
            playback_speed: Number(playbackSpeed.value) || 1,
            bitrate_kbps: Number(bitrateKbps.value) || 3000,
            encode_quality: encodeQuality.value || 'balanced',
            encode_mode: encodeMode.value || 'vbr',
            encode_crf: encodeCrf.value,
            output_codec: effectiveOutputCodec.value,
            scale_bitrate_with_speed: scaleBitrateWithSpeed.value,
            tonemap_hdr: Boolean(tonemapHdr.value && selectedIsHdr.value),
            tonemap_algorithm: tonemapAlgorithm.value || 'mobius',
            embed_captions: Boolean(embedCaptions.value && captionTracks.value.length),
            caption_lang: captionLang.value,
            caption_font: captionFont.value,
            caption_ktv: Boolean(embedCaptions.value && captionKtv.value),
          }),
        ),
      })
      if (response.status === 429) {
        const data = await response.json().catch(() => ({})) as {
          error?: string
          queue_count?: number
          max_queue?: number
        }
        applyQueueStatus({
          total_count: data.queue_count,
          max_queue: data.max_queue,
          available_slots: 0,
        })
        const message = data.error || `佇列已滿（${queueCount.value}/${queueMax.value}），請稍後再試`
        setStatus('error', retro ? `❌ 錯誤：${message}` : `❌ ${message}`)
        showProgressBar.value = false
        if (retro) statusBarMsg.value = message
        return
      }
      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`)
      }
      await parseSseResponse(response, retro)
      if (activeJobId.value) throw new Error('進度連線提前結束')
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error)
      setStatus('error', retro ? `錯誤：${message}` : `連線中斷：${message}`)
      showProgressBar.value = false
      if (retro) statusBarMsg.value = '發生錯誤，請重試'
    } finally {
      activeJobId.value = null
      showCancelBtn.value = false
      processLoading.value = false
      fetchLoading.value = false
      fetchQueueStatus()
    }
  }

  async function cancelProcess(retro = false) {
    const jobId = activeJobId.value
    if (!jobId || cancelBtnDisabled.value) return
    cancelBtnDisabled.value = true
    setStatus('spin', '正在取消...')
    if (retro) statusBarMsg.value = '正在取消...'
    const request = new AbortController()
    const timeout = setTimeout(() => request.abort(), 8000)
    try {
      const response = await fetch('/api/process/cancel', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ job_id: jobId }),
        signal: request.signal,
      })
      const data = await response.json()
      if (!response.ok || !data.ok) throw new Error(data.error || '伺服器未確認取消')
    } catch (error) {
      if (activeJobId.value !== jobId) return
      cancelBtnDisabled.value = false
      const reason = request.signal.aborted ? '請求逾時' : error instanceof Error ? error.message : '連線失敗'
      const message = `取消失敗（${reason}），請重試`
      setStatus('error', message)
      if (retro) statusBarMsg.value = message
    } finally {
      clearTimeout(timeout)
    }
  }

  function showResult(url: string, retro = false) {
    resultUrl.value = url
    showResultBox.value = true
    copyBtnText.value = retro ? retroCopyLabel(false) : modernCopyLabel(false)
    previewSpeed.value = 1
  }

  function retroCopyLabel(copied: boolean) {
    return copied ? '已複製 ✓' : '複製(C)'
  }

  function modernCopyLabel(copied: boolean) {
    return copied ? '✓ 已複製' : '複製'
  }

  async function copyUrl(retro = false) {
    const setCopied = (ok: boolean) => {
      if (retro) {
        copyBtnText.value = ok ? '已複製 ✓' : '請手動複製'
      } else {
        copyBtnText.value = ok ? '✓ 已複製' : '請手動複製↑'
      }
      const resetLabel = retro ? '複製(C)' : '複製'
      setTimeout(() => {
        copyBtnText.value = resetLabel
      }, retro ? 2500 : 2000)
    }

    const fallback = () => {
      const textarea = document.createElement('textarea')
      textarea.value = resultUrl.value
      textarea.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0'
      document.body.appendChild(textarea)
      textarea.focus()
      textarea.select()
      let ok = false
      try {
        ok = document.execCommand('copy')
      } catch {
        /* execCommand may fail on some browsers */
      }
      document.body.removeChild(textarea)
      setCopied(ok)
    }

    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(resultUrl.value)
        setCopied(true)
      } catch {
        fallback()
      }
    } else {
      fallback()
    }
  }

  async function uploadCookie(file: File | undefined, retro = false) {
    cookieStore.cookieUploadMsg.value = ''
    if (!file) {
      alert('請先選擇 cookies.txt 檔案')
      return
    }
    try {
      const content = await file.text()
      const result = cookieStore.saveCookieFromFile(content, file.name)
      if (!result.ok) {
        alert(result.error)
        return
      }
      cookieStore.cookieUploadMsg.value = result.message
      cookieStore.updateCookieWarningForUrl(urlInput.value)
      if (retro) statusBarMsg.value = result.message
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error)
      alert(`讀取失敗：${message}`)
    }
  }

  function clearCookiePlatform(platform: 'bilibili' | 'youtube', retro = false) {
    cookieStore.clearCookie(platform)
    cookieStore.updateCookieWarningForUrl(urlInput.value)
    if (retro) statusBarMsg.value = 'Cookie 已清除'
  }

  function onPreviewSpeedChange(speed: number, videoEl: HTMLVideoElement | null) {
    previewSpeed.value = speed
    if (videoEl) {
      videoEl.preservesPitch = true
      videoEl.playbackRate = speed
    }
  }

  function onResultVideoLoaded(videoEl: HTMLVideoElement | null) {
    if (videoEl) {
      videoEl.preservesPitch = true
      videoEl.playbackRate = previewSpeed.value
    }
  }

  return {
    ...cookieStore,
    urlInput,
    keyPhrase,
    ttl,
    playbackSpeed,
    playbackSpeedForcesReencode,
    playbackSpeedReencodeWarning,
    bitrateKbps,
    sourceBitrateKbps,
    vbrBitratePresets,
    cbrBitratePresets,
    bitrateSelectOptions,
    bitrateCeilingKbps,
    bitrateFieldLabel,
    bitrateFieldHint,
    usingSourceBitrate,
    scaleBitrateWithSpeed,
    encodeMode,
    encodeModeOptions,
    outputMode,
    outputModeOptions,
    setOutputMode,
    originalModeDisabled,
    showAdvancedEncoding,
    outputModeHint,
    tonemapHdr,
    tonemapHdrHint,
    tonemapAlgorithm,
    tonemapAlgorithmOptions,
    tonemapAlgorithmHint,
    embedCaptions,
    embedCaptionsHint,
    captionTracks,
    captionLang,
    captionFonts,
    captionFont,
    captionKtv,
    captionTrackLabel,
    selectedIsHdr,
    effectiveOutputCodec,
    encodeCrf,
    encodeCrfConfig,
    encodeCrfLabel,
    crfRangeLabels: CRF_RANGE_LABELS,
    encodeQuality,
    compatMode,
    allFormats,
    filteredFormats,
    pagedFormats,
    formatPage,
    formatPageCount,
    formatPageStart,
    showFormatPager,
    setFormatPage,
    selectedFormat,
    selectedIdx,
    codecFamilies,
    codecFamily,
    setCodecFamily,
    videoMeta,
    showVideoMeta,
    fmtTableMessage,
    fmtTableError,
    fmtCountShown,
    fmtCountTotal,
    fmtCountLabel,
    retroFmtCountLabel,
    fetchLoading,
    processLoading,
    activeJobId,
    statusDotClass,
    statusMsg,
    statusBarMsg,
    showStatusBox,
    showProgressBar,
    showResultBox,
    resultUrl,
    copyBtnText,
    previewSpeed,
    hwEncoderLabel,
    selInfoText,
    showCancelBtn,
    cancelBtnDisabled,
    queueCount,
    queueMax,
    queueAvailableSlots,
    queueLabel,
    queueFull,
    fetchQueueStatus,
    cookiePanelText,
    onUrlInput,
    loadHwaccelStatus,
    applyCodecFilter,
    selectFormat,
    fetchFormats,
    startProcess,
    cancelProcess,
    copyUrl,
    uploadCookie,
    clearCookiePlatform,
    onPreviewSpeedChange,
    onResultVideoLoaded,
  }
}
