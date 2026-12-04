import { useCallback, useEffect, useId, useRef, useState } from 'react';
import * as api from '../api';
import { useI18n } from '../i18n';
import Dialog from './ui/Dialog';
import { PLATFORM_LABEL_KEYS, PLATFORM_ORDER as ORDERED_PLATFORMS, platformIcon } from './platformMeta';

interface Props {
  onClose: () => void;
  onSuccess: () => void;
  initialPlatform?: api.PlatformKind;
}

type DouyinStatus = 'loading' | 'pending' | 'syncing' | 'success' | 'expired' | 'failed';
type BilibiliStatus = 'loading' | 'pending' | 'scanned' | 'success' | 'expired' | 'failed';
type ZhihuStatus = 'idle' | 'pending' | 'logged_in' | 'expired' | 'failed';
type YoutubeStatus = 'idle' | 'opening' | 'pending' | 'logged_in' | 'failed';

/** 平台展示顺序与图标来自 platformMeta：这里不再手写第四次。 */
const PLATFORM_ORDER: api.PlatformKind[] = ORDERED_PLATFORMS;

const MAX_AUTOMATIC_QR_RENEWALS = 3;

function Spinner({ color = 'accent' }: { color?: 'accent' | 'pink' | 'blue' }) {
  const border = color === 'pink' ? 'border-pink-200 border-t-pink-600' : color === 'blue' ? 'border-blue-200 border-t-blue-600' : 'border-accent/20 border-t-accent';
  return <span className={`w-8 h-8 rounded-full border-3 animate-spin ${border}`} />;
}

export default function LoginModal({ onClose, onSuccess, initialPlatform = 'douyin' }: Props) {
  const { t } = useI18n();
  const titleId = useId();
  const [platform, setPlatform] = useState<api.PlatformKind>(initialPlatform);
  const [platformsReady, setPlatformsReady] = useState(false);
  const [switchingPlatform, setSwitchingPlatform] = useState(false);
  const [loggedInPlatforms, setLoggedInPlatforms] = useState<Set<api.PlatformKind>>(() => new Set());
  const [dyQrImg, setDyQrImg] = useState<string | null>(null);
  const [dyStatus, setDyStatus] = useState<DouyinStatus>('loading');
  const [dyMessage, setDyMessage] = useState('');
  const [dyWindowOpened, setDyWindowOpened] = useState(false);
  const [biliQrKey, setBiliQrKey] = useState<string | null>(null);
  const [biliQrImg, setBiliQrImg] = useState<string | null>(null);
  const [biliStatus, setBiliStatus] = useState<BilibiliStatus>('loading');
  const [biliMessage, setBiliMessage] = useState('');
  const [zhihuStatus, setZhihuStatus] = useState<ZhihuStatus>('idle');
  const [zhihuPollingReady, setZhihuPollingReady] = useState(false);
  const [zhihuMessage, setZhihuMessage] = useState('');
  const [zhihuQrImg, setZhihuQrImg] = useState<string | null>(null);
  // YouTube 不是扫码：浏览器窗口由后端打开，用户自己在里面完成 Google 登录。
  const [youtubeStatus, setYoutubeStatus] = useState<YoutubeStatus>('idle');
  const [youtubeMessage, setYoutubeMessage] = useState('');
  const [youtubeWindowOpened, setYoutubeWindowOpened] = useState(false);

  const dyPollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const biliPollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const zhihuPollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const youtubePollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const youtubeCookieInputRef = useRef<HTMLInputElement | null>(null);
  const [youtubeBrowsers, setYoutubeBrowsers] = useState<api.BrowserCookieSource[]>([]);
  const [importingBrowser, setImportingBrowser] = useState<string | null>(null);
  const completionTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const mountedRef = useRef(false);
  const platformRef = useRef<api.PlatformKind>(initialPlatform);
  const generationRef = useRef(0);
  const [loginGeneration, setLoginGeneration] = useState(0);
  const renewalCountRef = useRef(0);
  const closingRef = useRef(false);
  const switchingRef = useRef(false);
  const tRef = useRef(t);
  const onSuccessRef = useRef(onSuccess);
  tRef.current = t;
  onSuccessRef.current = onSuccess;

  const clearPoll = (ref: React.MutableRefObject<ReturnType<typeof setInterval> | null>) => {
    if (ref.current) clearInterval(ref.current);
    ref.current = null;
  };

  const clearCompletionTimer = () => {
    if (completionTimerRef.current) clearTimeout(completionTimerRef.current);
    completionTimerRef.current = null;
  };

  const invalidateLogin = useCallback(() => {
    generationRef.current += 1;
    clearPoll(dyPollRef);
    clearPoll(biliPollRef);
    clearPoll(zhihuPollRef);
    clearPoll(youtubePollRef);
    clearCompletionTimer();
  }, []);

  const isCurrentLogin = useCallback((generation: number, expectedPlatform: api.PlatformKind) => (
    mountedRef.current
    && !closingRef.current
    && generationRef.current === generation
    && platformRef.current === expectedPlatform
  ), []);

  const scheduleSuccess = useCallback((generation: number, expectedPlatform: api.PlatformKind) => {
    clearCompletionTimer();
    completionTimerRef.current = setTimeout(() => {
      if (isCurrentLogin(generation, expectedPlatform)) onSuccessRef.current();
    }, 900);
  }, [isCurrentLogin]);

  const cancelAbandonedStart = useCallback((expectedPlatform: 'douyin' | 'zhihu') => {
    // Do not cancel a newer retry for the same platform: its worker is shared.
    if (!closingRef.current && mountedRef.current && platformRef.current === expectedPlatform) return;
    const cancel = expectedPlatform === 'douyin' ? api.loginCancel : api.zhihuLoginCancel;
    void cancel().catch((error) => console.warn('Abandoned login cancellation failed:', error));
  }, []);

  const loadDouyin = useCallback(async (generation: number) => {
    if (!isCurrentLogin(generation, 'douyin')) return;
    setDyStatus('loading');
    setDyQrImg(null);
    setDyWindowOpened(false);
    setDyMessage(tRef.current('loggingIn'));
    try {
      const result = await api.douyinGenerateQr();
      if (!isCurrentLogin(generation, 'douyin')) {
        cancelAbandonedStart('douyin');
        return;
      }
      if (result.data?.status === 'syncing' || result.data?.status === 'logged_in') {
        setDyStatus(result.data.status === 'syncing' ? 'syncing' : 'success');
        setDyMessage(tRef.current(result.data.status === 'syncing' ? 'loginSyncing' : 'loginSuccessDone'));
        if (result.data.status === 'logged_in') scheduleSuccess(generation, 'douyin');
        return;
      }
      if (!result.success || !result.data?.qrcode_image_base64) {
        throw new Error('QR generation failed');
      }
      if (!isCurrentLogin(generation, 'douyin')) return;
      setDyQrImg(result.data.qrcode_image_base64);
      setDyStatus('pending');
      setDyMessage(tRef.current('scanWithDouyinApp'));
    } catch (error) {
      if (!isCurrentLogin(generation, 'douyin')) return;
      console.warn('Douyin QR generation failed:', error);
      setDyStatus('failed');
      setDyMessage(tRef.current('networkError'));
    }
  }, [cancelAbandonedStart, isCurrentLogin, scheduleSuccess]);

  const loadBilibili = useCallback(async (generation: number) => {
    if (!isCurrentLogin(generation, 'bilibili')) return;
    setBiliStatus('loading');
    setBiliQrKey(null);
    setBiliQrImg(null);
    setBiliMessage(tRef.current('loggingIn'));
    try {
      const result = await api.bilibiliGenerateQr();
      if (!result.success || !result.data?.qrcode_key || !result.data.qrcode_image_base64) throw new Error('QR generation failed');
      if (!isCurrentLogin(generation, 'bilibili')) return;
      setBiliQrKey(result.data.qrcode_key);
      setBiliQrImg(result.data.qrcode_image_base64);
      setBiliStatus('pending');
      setBiliMessage(tRef.current('scanWithBiliApp'));
    } catch (error) {
      if (!isCurrentLogin(generation, 'bilibili')) return;
      console.warn('Bilibili QR generation failed:', error);
      setBiliStatus('failed');
      setBiliMessage(tRef.current('networkError'));
    }
  }, [isCurrentLogin]);

  const loadZhihu = useCallback(async (generation: number) => {
    if (!isCurrentLogin(generation, 'zhihu')) return;
    setZhihuStatus('pending');
    setZhihuPollingReady(false);
    setZhihuQrImg(null);
    setZhihuMessage(tRef.current('zhihuLoginOpening'));
    try {
      const result = await api.zhihuLoginStart();
      if (!isCurrentLogin(generation, 'zhihu')) {
        cancelAbandonedStart('zhihu');
        return;
      }
      if (!result.success || result.status === 'failed' || result.status === 'expired') {
        setZhihuStatus(result.status === 'expired' ? 'expired' : 'failed');
        setZhihuMessage(result.message || tRef.current('loginFailed'));
        return;
      }
      if (result.status === 'logged_in') {
        setZhihuStatus('logged_in');
        setZhihuMessage(result.message || tRef.current('zhihuLoginSuccess'));
        scheduleSuccess(generation, 'zhihu');
        return;
      }
      const qrImage = result.qrcode_image_base64 || null;
      setZhihuQrImg(qrImage);
      // The worker starts before Zhihu has rendered a complete QR canvas.
      // Never instruct users to scan until a real image is available.
      setZhihuMessage(qrImage ? (result.message || tRef.current('zhihuLoginWaiting')) : tRef.current('zhihuLoginOpening'));
      setZhihuPollingReady(true);
    } catch (error) {
      if (!isCurrentLogin(generation, 'zhihu')) return;
      console.warn('Zhihu login start failed:', error);
      setZhihuStatus('failed');
      setZhihuPollingReady(false);
      setZhihuMessage(tRef.current('networkError'));
    }
  }, [cancelAbandonedStart, isCurrentLogin, scheduleSuccess]);

  const loadYoutube = useCallback(async (generation: number) => {
    if (!isCurrentLogin(generation, 'youtube')) return;
    setYoutubeStatus('opening');
    setYoutubeMessage(tRef.current('youtubeOpeningWindow'));
    setYoutubeWindowOpened(true);
    try {
      const result = await api.youtubeLoginStart();
      if (!isCurrentLogin(generation, 'youtube')) {
        void api.youtubeLoginCancel().catch((error) => console.warn('Abandoned YouTube login cancel failed:', error));
        return;
      }
      if (!result.success) {
        setYoutubeStatus('failed');
        setYoutubeMessage(result.message || tRef.current('loginFailed'));
        return;
      }
      if (result.status === 'logged_in') {
        setYoutubeStatus('logged_in');
        setYoutubeMessage(result.message || tRef.current('youtubeLoginSuccess'));
        scheduleSuccess(generation, 'youtube');
        return;
      }
      setYoutubeStatus('pending');
      setYoutubeMessage(result.message || tRef.current('youtubeWaitingLogin'));
    } catch (error) {
      if (!isCurrentLogin(generation, 'youtube')) return;
      console.warn('YouTube login start failed:', error);
      setYoutubeStatus('failed');
      setYoutubeMessage(tRef.current('networkError'));
    }
  }, [isCurrentLogin, scheduleSuccess]);

  useEffect(() => {
    if (platform !== 'youtube' || youtubeBrowsers.length > 0) return;
    let cancelled = false;
    void api.getYoutubeBrowserSources()
      .then((result) => {
        if (cancelled || !mountedRef.current) return;
        setYoutubeBrowsers(result.browsers || []);
      })
      .catch((error) => console.warn('List browser cookie sources failed:', error));
    return () => { cancelled = true; };
  }, [platform, youtubeBrowsers.length]);

  const handleBrowserImport = useCallback(async (browser: string) => {
    setImportingBrowser(browser);
    setYoutubeMessage('');
    try {
      const result = await api.importYoutubeFromBrowser(browser);
      if (result.success) {
        setYoutubeStatus('logged_in');
        setYoutubeMessage(result.message || tRef.current('youtubeImportSuccess'));
        scheduleSuccess(generationRef.current, 'youtube');
      } else {
        // 后端已把失败分成"退出浏览器/需要 cookies.txt/没登录"三类，原样展示。
        setYoutubeStatus('failed');
        setYoutubeMessage(result.message || tRef.current('loginFailed'));
      }
    } catch (error) {
      console.warn('Browser cookie import failed:', error);
      setYoutubeStatus('failed');
      setYoutubeMessage(tRef.current('networkError'));
    } finally {
      setImportingBrowser(null);
    }
  }, [scheduleSuccess]);

  const handleImportCookies = useCallback(async (file: File) => {
    setYoutubeStatus('opening');
    setYoutubeMessage('');
    try {
      const text = await file.text();
      const result = await api.youtubeImportCookies(text);
      if (result.success) {
        setYoutubeStatus('logged_in');
        setYoutubeMessage(tRef.current('youtubeImportSuccess'));
        scheduleSuccess(generationRef.current, 'youtube');
      } else {
        setYoutubeStatus('failed');
        setYoutubeMessage(result.message || tRef.current('loginFailed'));
      }
    } catch (error) {
      console.warn('YouTube cookie import failed:', error);
      setYoutubeStatus('failed');
      setYoutubeMessage(tRef.current('networkError'));
    }
  }, [scheduleSuccess]);

  const restartLogin = useCallback((expectedPlatform: api.PlatformKind, automatic = false) => {
    if (!mountedRef.current || closingRef.current || platformRef.current !== expectedPlatform) return;
    if (automatic && renewalCountRef.current >= MAX_AUTOMATIC_QR_RENEWALS) return;
    renewalCountRef.current = automatic ? renewalCountRef.current + 1 : 0;
    invalidateLogin();
    const generation = generationRef.current;
    setLoginGeneration(generation);
    if (expectedPlatform === 'douyin') void loadDouyin(generation);
    else if (expectedPlatform === 'bilibili') void loadBilibili(generation);
    else if (expectedPlatform === 'zhihu') void loadZhihu(generation);
    else void loadYoutube(generation);
  }, [invalidateLogin, loadBilibili, loadDouyin, loadYoutube, loadZhihu]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      invalidateLogin();
    };
  }, [invalidateLogin]);

  useEffect(() => {
    let cancelled = false;
    void api.listPlatforms()
      .then((result) => {
        if (cancelled || !mountedRef.current) return;
        const loggedIn = new Set<api.PlatformKind>(
          (result.platforms || []).filter((item) => item.is_logged_in).map((item) => item.platform),
        );
        setLoggedInPlatforms(loggedIn);
        setPlatform((current) => loggedIn.has(current)
          ? PLATFORM_ORDER.find((candidate) => !loggedIn.has(candidate)) || current
          : current);
      })
      .catch((error) => {
        // A transient status-read failure must not falsely disable a login option.
        console.warn('Platform login status load failed:', error);
      })
      .finally(() => {
        if (!cancelled && mountedRef.current) setPlatformsReady(true);
      });
    return () => { cancelled = true; };
  }, []);

  useEffect(() => {
    platformRef.current = platform;
    if (!platformsReady || loggedInPlatforms.has(platform)) return;
    // YouTube 的登录会弹出一个真实浏览器窗口：只选中标签页就自动开窗是打扰。
    // 它由用户点"打开登录窗口"显式启动；其余平台仍是扫码，照旧自动生成二维码。
    if (platform === 'youtube') {
      invalidateLogin();
      setYoutubeStatus('idle');
      setYoutubeMessage('');
      setYoutubeWindowOpened(false);
      return;
    }
    restartLogin(platform);
    return invalidateLogin;
  }, [platform, platformsReady, loggedInPlatforms, invalidateLogin, restartLogin]);

  useEffect(() => {
    if (!platformsReady || platform !== 'youtube' || youtubeStatus !== 'pending') return;
    const generation = generationRef.current;
    let inFlight = false;
    let cancelled = false;
    let consecutiveFailures = 0;
    youtubePollRef.current = setInterval(async () => {
      if (inFlight || !isCurrentLogin(generation, 'youtube')) return;
      inFlight = true;
      try {
        const result = await api.youtubeLoginStatus();
        if (cancelled || !isCurrentLogin(generation, 'youtube')) return;
        consecutiveFailures = 0;
        if (result.status === 'logged_in') {
          clearPoll(youtubePollRef);
          setYoutubeStatus('logged_in');
          setYoutubeMessage(result.message || tRef.current('youtubeLoginSuccess'));
          scheduleSuccess(generation, 'youtube');
        } else if (result.status === 'failed') {
          clearPoll(youtubePollRef);
          setYoutubeStatus('failed');
          setYoutubeMessage(result.message || tRef.current('loginFailed'));
        } else if (result.status === 'expired') {
          clearPoll(youtubePollRef);
          setYoutubeStatus('failed');
          setYoutubeMessage(result.message || tRef.current('qrExpiredClickRefresh'));
        } else {
          setYoutubeMessage(result.message || tRef.current('youtubeWaitingLogin'));
        }
      } catch (error) {
        if (cancelled || !isCurrentLogin(generation, 'youtube')) return;
        console.warn('YouTube login status poll failed:', error);
        if (++consecutiveFailures >= 3) {
          clearPoll(youtubePollRef);
          setYoutubeStatus('failed');
          setYoutubeMessage(tRef.current('networkError'));
        }
      } finally {
        inFlight = false;
      }
    }, 2000);
    return () => { cancelled = true; clearPoll(youtubePollRef); };
  }, [isCurrentLogin, loginGeneration, platform, platformsReady, scheduleSuccess, youtubeStatus]);

  useEffect(() => {
    if (!platformsReady || platform !== 'douyin' || (dyStatus !== 'pending' && dyStatus !== 'syncing')) return;
    const generation = generationRef.current;
    let inFlight = false;
    let cancelled = false;
    let consecutiveFailures = 0;
    dyPollRef.current = setInterval(async () => {
      if (inFlight || !isCurrentLogin(generation, 'douyin')) return;
      inFlight = true;
      try {
        const result = await api.loginStatus();
        if (cancelled || !isCurrentLogin(generation, 'douyin')) return;
        consecutiveFailures = 0;
        if (result.status === 'pending') setDyQrImg(result.qrcode_image_base64 || null);
        if (result.status === 'syncing') {
          setDyStatus('syncing');
          setDyMessage(tRef.current('loginSyncing'));
        } else if (result.status === 'logged_in') {
          clearPoll(dyPollRef);
          setDyStatus('success');
          setDyMessage(tRef.current('loginSuccessDone'));
          scheduleSuccess(generation, 'douyin');
        } else if (result.status === 'failed') {
          clearPoll(dyPollRef);
          setDyQrImg(null);
          setDyStatus(dyStatus === 'syncing' ? 'success' : 'failed');
          setDyMessage(tRef.current(dyStatus === 'syncing' ? 'loginSuccessDone' : 'loginFailed'));
          if (dyStatus === 'syncing') scheduleSuccess(generation, 'douyin');
        } else if (result.status === 'expired') {
          clearPoll(dyPollRef);
          setDyQrImg(null);
          if (dyStatus === 'syncing') {
            setDyStatus('success');
            setDyMessage(tRef.current('loginSuccessDone'));
            scheduleSuccess(generation, 'douyin');
          } else {
            setDyStatus('expired');
            setDyMessage(tRef.current('qrExpiredClickRefresh'));
            restartLogin('douyin', true);
          }
        }
      } catch (error) {
        if (cancelled || !isCurrentLogin(generation, 'douyin')) return;
        console.warn('Douyin login status poll failed:', error);
        if (++consecutiveFailures >= 3) {
          clearPoll(dyPollRef);
          setDyQrImg(null);
          setDyStatus(dyStatus === 'syncing' ? 'success' : 'failed');
          setDyMessage(tRef.current(dyStatus === 'syncing' ? 'loginSuccessDone' : 'networkError'));
          if (dyStatus === 'syncing') scheduleSuccess(generation, 'douyin');
        }
      } finally {
        inFlight = false;
      }
    }, 1500);
    return () => { cancelled = true; clearPoll(dyPollRef); };
  }, [dyStatus, isCurrentLogin, loginGeneration, platform, platformsReady, restartLogin, scheduleSuccess]);

  useEffect(() => {
    if (!platformsReady || platform !== 'bilibili' || !biliQrKey || biliStatus === 'success' || biliStatus === 'expired' || biliStatus === 'failed') return;
    const generation = generationRef.current;
    let inFlight = false;
    let cancelled = false;
    let consecutiveFailures = 0;
    biliPollRef.current = setInterval(async () => {
      if (inFlight || !isCurrentLogin(generation, 'bilibili')) return;
      inFlight = true;
      try {
        const result = await api.bilibiliPollQr(biliQrKey);
        if (cancelled || !isCurrentLogin(generation, 'bilibili')) return;
        consecutiveFailures = 0;
        if (result.status === 'confirmed' || result.status === 'success') {
          clearPoll(biliPollRef);
          setBiliStatus('success');
          setBiliMessage(tRef.current('bilibiliLoginSuccess'));
          scheduleSuccess(generation, 'bilibili');
        } else if (result.status === 'scanned') {
          setBiliStatus('scanned');
          setBiliMessage(tRef.current('bilibiliQrScanned'));
        } else if (result.status === 'expired') {
          clearPoll(biliPollRef);
          setBiliQrImg(null);
          setBiliStatus('expired');
          setBiliMessage(tRef.current('qrExpiredClickRefresh'));
          restartLogin('bilibili', true);
        } else if (result.status === 'failed' || result.status === 'error' || !result.success) {
          clearPoll(biliPollRef);
          setBiliQrImg(null);
          setBiliStatus('failed');
          setBiliMessage(result.message || tRef.current('loginFailed'));
        }
      } catch (error) {
        if (cancelled || !isCurrentLogin(generation, 'bilibili')) return;
        console.warn('Bilibili login status poll failed:', error);
        if (++consecutiveFailures >= 3) {
          clearPoll(biliPollRef);
          setBiliQrImg(null);
          setBiliStatus('failed');
          setBiliMessage(tRef.current('networkError'));
        }
      } finally {
        inFlight = false;
      }
    }, 1500);
    return () => { cancelled = true; clearPoll(biliPollRef); };
  }, [biliQrKey, biliStatus, isCurrentLogin, loginGeneration, platform, platformsReady, restartLogin, scheduleSuccess]);

  useEffect(() => {
    if (!platformsReady || platform !== 'zhihu' || !zhihuPollingReady || zhihuStatus !== 'pending') return;
    const generation = generationRef.current;
    let inFlight = false;
    let cancelled = false;
    let consecutiveFailures = 0;
    zhihuPollRef.current = setInterval(async () => {
      if (inFlight || !isCurrentLogin(generation, 'zhihu')) return;
      inFlight = true;
      try {
        const result = await api.zhihuLoginStatus();
        if (cancelled || !isCurrentLogin(generation, 'zhihu')) return;
        consecutiveFailures = 0;
        const qrImage = result.qrcode_image_base64 || null;
        setZhihuQrImg(qrImage);
        setZhihuMessage(qrImage ? (result.message || tRef.current('zhihuLoginWaiting')) : tRef.current('zhihuLoginOpening'));
        if (result.status === 'logged_in') {
          clearPoll(zhihuPollRef);
          setZhihuStatus('logged_in');
          setZhihuPollingReady(false);
          scheduleSuccess(generation, 'zhihu');
        } else if (result.status === 'expired' || result.status === 'failed') {
          clearPoll(zhihuPollRef);
          setZhihuQrImg(null);
          setZhihuStatus(result.status);
          setZhihuPollingReady(false);
          setZhihuMessage(result.message || tRef.current(result.status === 'expired' ? 'qrExpiredClickRefresh' : 'loginFailed'));
          if (result.status === 'expired') restartLogin('zhihu', true);
        }
      } catch (error) {
        if (cancelled || !isCurrentLogin(generation, 'zhihu')) return;
        console.warn('Zhihu login status poll failed:', error);
        if (++consecutiveFailures >= 3) {
          clearPoll(zhihuPollRef);
          setZhihuQrImg(null);
          setZhihuStatus('failed');
          setZhihuPollingReady(false);
          setZhihuMessage(tRef.current('networkError'));
        }
      } finally {
        inFlight = false;
      }
    }, 1500);
    return () => { cancelled = true; clearPoll(zhihuPollRef); };
  }, [isCurrentLogin, loginGeneration, platform, platformsReady, restartLogin, scheduleSuccess, zhihuPollingReady, zhihuStatus]);

  const switchPlatform = async (next: api.PlatformKind) => {
    if (!platformsReady || closingRef.current || switchingRef.current || next === platform || loggedInPlatforms.has(next)) return;
    switchingRef.current = true;
    setSwitchingPlatform(true);
    const previousPlatform = platformRef.current;
    const previousDouyinStatus = dyStatus;
    const previousZhihuStatus = zhihuStatus;
    invalidateLogin();
    if (previousPlatform === 'douyin' && (previousDouyinStatus === 'pending' || previousDouyinStatus === 'loading')) {
      try { await api.loginCancel(); } catch (error) { console.warn('Douyin login cancel failed:', error); }
    }
    if (previousPlatform === 'zhihu' && previousZhihuStatus === 'pending') {
      try { await api.zhihuLoginCancel(); } catch (error) { console.warn('Zhihu login cancel failed:', error); }
    }
    if (previousPlatform === 'youtube' && (youtubeStatus === 'pending' || youtubeStatus === 'opening')) {
      try { await api.youtubeLoginCancel(); } catch (error) { console.warn('YouTube login cancel failed:', error); }
    }
    if (mountedRef.current && !closingRef.current) {
      platformRef.current = next;
      setPlatform(next);
      setSwitchingPlatform(false);
    }
    switchingRef.current = false;
  };

  const handleClose = async () => {
    if (closingRef.current) return;
    closingRef.current = true;
    const currentPlatform = platformRef.current;
    const completed = currentPlatform === 'douyin'
      ? dyStatus === 'syncing' || dyStatus === 'success'
      : currentPlatform === 'bilibili'
        ? biliStatus === 'success'
        : currentPlatform === 'zhihu'
          ? zhihuStatus === 'logged_in'
          : youtubeStatus === 'logged_in';
    invalidateLogin();
    if (currentPlatform === 'douyin' && (dyStatus === 'pending' || dyStatus === 'loading')) {
      try { await api.loginCancel(); } catch (error) { console.warn('Douyin login cancel failed:', error); }
    }
    if (currentPlatform === 'zhihu' && zhihuStatus === 'pending') {
      try { await api.zhihuLoginCancel(); } catch (error) { console.warn('Zhihu login cancel failed:', error); }
    }
    if (currentPlatform === 'youtube' && (youtubeStatus === 'pending' || youtubeStatus === 'opening')) {
      try { await api.youtubeLoginCancel(); } catch (error) { console.warn('YouTube login cancel failed:', error); }
    }
    if (completed) onSuccessRef.current();
    onClose();
  };

  const platformTabs = PLATFORM_ORDER.map((id) => ({
    id,
    label: t(PLATFORM_LABEL_KEYS[id]),
    icon: platformIcon(id) ?? '',
  }));
  const allPlatformsLoggedIn = platformsReady && PLATFORM_ORDER.every((item) => loggedInPlatforms.has(item));
  const loginCompleted = platform === 'douyin'
    ? dyStatus === 'syncing' || dyStatus === 'success'
    : platform === 'bilibili'
      ? biliStatus === 'success'
      : platform === 'zhihu'
        ? zhihuStatus === 'logged_in'
        : youtubeStatus === 'logged_in';
  const title = allPlatformsLoggedIn
    ? t('allPlatformsLoggedIn')
    : platform === 'douyin'
      ? dyStatus === 'success' ? t('loginSuccessDone') : dyStatus === 'syncing' ? t('loginSyncing') : t('loginDouyin')
      : platform === 'bilibili'
        ? biliStatus === 'success' ? t('bilibiliLoginSuccess') : t('loginBilibili')
        : platform === 'zhihu'
          ? zhihuStatus === 'logged_in' ? t('zhihuLoginSuccess') : t('loginZhihu')
          : youtubeStatus === 'logged_in' ? t('youtubeLoginSuccess') : t('loginYoutube');
  const instructions = platform === 'douyin'
    ? [t('scanWithDouyinApp'), t('douyinStep2'), t('douyinStep3')]
    : platform === 'bilibili'
      ? [t('scanWithBiliApp'), t('biliStep2'), t('biliStep3')]
      : platform === 'zhihu'
        ? zhihuStatus === 'pending' && !zhihuQrImg
          ? [t('zhihuLoginOpening')]
          : [t('zhihuStep1'), t('zhihuStep2'), t('zhihuStep3')]
        : [t('youtubeLoginHint')];

  return (
    <Dialog onClose={handleClose} labelledBy={titleId} className="bg-[var(--color-panel)] rounded-2xl p-7 w-full max-w-[420px] flex flex-col items-center gap-4 shadow-2xl border border-[var(--color-border)] animate-scale-up">
      <div className="w-full flex items-center bg-black/5 p-1 rounded-xl">
        {platformTabs.map((tab) => {
          const disabled = !platformsReady || switchingPlatform || loggedInPlatforms.has(tab.id);
          return (
            <button
              key={tab.id}
              type="button"
              disabled={disabled}
              aria-disabled={disabled}
              title={loggedInPlatforms.has(tab.id) ? t('loggedIn') : undefined}
              onClick={() => void switchPlatform(tab.id)}
              className={`flex-1 flex items-center justify-center gap-1.5 py-1.5 rounded-lg text-xs font-semibold transition-all ${disabled ? 'text-[var(--color-ink-muted)] opacity-50 cursor-not-allowed' : platform === tab.id ? 'bg-white text-accent shadow-xs cursor-pointer' : 'text-[var(--color-ink-muted)] hover:text-[var(--color-ink)] cursor-pointer'}`}
            >
              <img src={tab.icon} alt="" aria-hidden="true" className="w-4 h-4 object-contain shrink-0" />
              <span>{tab.label}</span>
            </button>
          );
        })}
      </div>
      <h2 id={titleId} className="font-title text-lg font-bold text-[var(--color-ink)] text-center">{title}</h2>
      {platform === 'douyin' && dyStatus === 'syncing' && !allPlatformsLoggedIn && <Spinner />}
      {!allPlatformsLoggedIn && !loginCompleted && (
        <>
          {platform !== 'youtube' && (<div className="w-52 h-52 rounded-2xl bg-black/[0.03] flex items-center justify-center relative border border-black/5 overflow-hidden p-2">
            {platform === 'douyin' && (
              <div className="flex flex-col items-center gap-3 text-center">
                {dyQrImg && <img src={dyQrImg.trim().startsWith('data:') ? dyQrImg.trim() : `data:image/png;base64,${dyQrImg.trim()}`} alt="Douyin QR Code" className={`w-44 h-44 object-contain rounded-xl ${dyStatus === 'expired' ? 'blur-xs opacity-30' : ''}`} />}
                {!dyQrImg && dyStatus !== 'failed' && dyStatus !== 'expired' && <Spinner />}
                {dyStatus === 'failed' && <><span className="text-3xl">❌</span><span className="text-xs text-red-500">{dyMessage || t('loginFailed')}</span><button type="button" disabled={switchingPlatform} onClick={() => restartLogin('douyin')} className="text-xs text-red-600 underline cursor-pointer">{t('retry')}</button></>}
                {dyStatus === 'expired' && <button type="button" disabled={switchingPlatform} onClick={() => restartLogin('douyin')} className="text-xs text-accent underline cursor-pointer">{t('qrExpiredClickRefresh')}</button>}
              </div>
            )}
            {platform === 'bilibili' && (
              <div className="relative flex items-center justify-center w-full h-full">
                {biliQrImg ? <img src={biliQrImg.trim().startsWith('data:') ? biliQrImg.trim() : `data:image/png;base64,${biliQrImg.trim()}`} alt="Bilibili QR Code" className="w-44 h-44 object-contain rounded-xl" /> : biliStatus === 'loading' ? <Spinner color="pink" /> : <span className="text-3xl">❌</span>}
                {(biliStatus === 'failed' || biliStatus === 'expired') && <button type="button" disabled={switchingPlatform} onClick={() => restartLogin('bilibili')} className="absolute bottom-2 text-xs text-red-600 underline cursor-pointer">{t('retry')}</button>}
              </div>
            )}
            {platform === 'zhihu' && (
              <div className="flex flex-col items-center justify-center gap-3 text-center p-3 w-full h-full">
                {zhihuQrImg ? (
                  <img src={zhihuQrImg.trim().startsWith('data:') ? zhihuQrImg.trim() : `data:image/png;base64,${zhihuQrImg.trim()}`} alt="Zhihu QR Code" className="w-44 h-44 object-contain bg-white p-1" />
                ) : (
                  <>
                    <img src="/platform-icons/zhihu.svg" alt="" aria-hidden="true" className="w-14 h-14 object-contain" />
                    {zhihuStatus === 'pending' && <Spinner color="blue" />}
                  </>
                )}
                <span className="text-xs font-semibold text-blue-700">
                  {zhihuStatus === 'failed'
                      ? (zhihuMessage || t('loginFailed'))
                      : zhihuStatus === 'expired'
                        ? t('qrExpiredClickRefresh')
                      : zhihuQrImg
                        ? t('zhihuLoginWaiting')
                        : t('zhihuLoginOpening')}
                </span>
                {(zhihuStatus === 'expired' || zhihuStatus === 'failed') && <button type="button" disabled={switchingPlatform} onClick={() => restartLogin('zhihu')} className="text-xs text-blue-700 underline cursor-pointer">{t('retry')}</button>}
              </div>
            )}
          </div>)}

          {/* YouTube 没有二维码：后端打开一个真实浏览器窗口，用户自己完成 Google 登录。 */}
          {platform === 'youtube' && (
            <div className="w-full flex flex-col items-center gap-3 rounded-2xl border border-black/5 bg-black/[0.02] p-4">
              <img src={platformIcon('youtube') ?? ''} alt="" aria-hidden="true" className="w-12 h-12 object-contain" />
              {(youtubeStatus === 'opening' || youtubeStatus === 'pending') && <Spinner />}
              <span className={`text-xs font-semibold text-center ${youtubeStatus === 'failed' ? 'text-red-500' : 'text-[var(--color-ink-soft)]'}`}>
                {youtubeStatus === 'failed'
                  ? (youtubeMessage || t('loginFailed'))
                  : youtubeStatus === 'logged_in'
                    ? t('youtubeLoginSuccess')
                    : youtubeStatus === 'pending'
                      ? t('youtubeWaitingLogin')
                      : youtubeStatus === 'opening'
                        ? t('youtubeOpeningWindow')
                        : t('youtubeLoginHint')}
              </span>
              {(youtubeStatus === 'idle' || youtubeStatus === 'failed') && (
                <button
                  type="button"
                  disabled={switchingPlatform}
                  onClick={() => {
                    invalidateLogin();
                    const generation = generationRef.current;
                    setLoginGeneration(generation);
                    void loadYoutube(generation);
                  }}
                  className="px-4 py-2 rounded-lg bg-accent text-white text-xs font-semibold hover:opacity-90 transition-opacity disabled:opacity-50 cursor-pointer"
                >
                  {youtubeStatus === 'failed' ? t('retry') : t('loginYoutube')}
                </button>
              )}
              {youtubeStatus === 'pending' && (
                <button
                  type="button"
                  onClick={async () => {
                    try { await api.youtubeWindowShow(); setYoutubeWindowOpened(true); }
                    catch (error) { console.warn('Show YouTube window failed:', error); }
                  }}
                  className="text-[11px] text-[var(--color-ink-muted)] hover:text-accent transition-colors underline cursor-pointer"
                >
                  {youtubeWindowOpened ? t('youtubeShowWindow') : t('youtubeWindowMissing')}
                </button>
              )}

              {/* 更省事的备选：直接读本机浏览器已登录的会话。
                  只列出"看起来装了"的浏览器；失败原因由后端分类返回。 */}
              {youtubeStatus !== 'logged_in' && youtubeBrowsers.some((item) => item.installed) && (
                <div className="w-full flex flex-col items-center gap-1.5 pt-2 border-t border-black/5">
                  <span className="text-[11px] text-[var(--color-ink-soft)]">{t('youtubeBrowserImport')}</span>
                  <div className="flex flex-wrap items-center justify-center gap-1.5">
                    {youtubeBrowsers.filter((item) => item.installed).map((item) => (
                      <button
                        key={item.id}
                        type="button"
                        disabled={switchingPlatform || importingBrowser !== null}
                        onClick={() => void handleBrowserImport(item.id)}
                        className="px-2.5 py-1 rounded-lg text-[11px] font-medium border border-[var(--color-border)] hover:bg-black/5 disabled:opacity-50 cursor-pointer"
                      >
                        {importingBrowser === item.id ? '…' : item.label}
                      </button>
                    ))}
                  </div>
                  <p className="text-[10px] leading-relaxed text-[var(--color-ink-muted)] text-center max-w-[320px]">
                    {t('youtubeBrowserHint')}
                  </p>
                </div>
              )}

              {/* 免输密码的备选：导入浏览器导出的 cookies.txt。
                  Windows 上 Chrome/Edge 的 cookie 被 App-Bound Encryption 加密，
                  后端读不到，但扩展导出的文件仍然可用。 */}
              {youtubeStatus !== 'logged_in' && (
                <div className="w-full flex flex-col items-center gap-1 pt-2 border-t border-black/5">
                  <button
                    type="button"
                    disabled={switchingPlatform || youtubeStatus === 'opening'}
                    onClick={() => youtubeCookieInputRef.current?.click()}
                    className="text-[11px] text-[var(--color-ink-soft)] hover:text-accent transition-colors underline cursor-pointer disabled:opacity-50"
                  >
                    {t('youtubeImportCookies')}
                  </button>
                  <p className="text-[10px] leading-relaxed text-[var(--color-ink-muted)] text-center max-w-[320px]">
                    {t('youtubeImportHint')}
                  </p>
                  <input
                    ref={youtubeCookieInputRef}
                    type="file"
                    accept=".txt,text/plain"
                    className="hidden"
                    onChange={(event) => {
                      const file = event.target.files?.[0];
                      if (file) void handleImportCookies(file);
                      event.target.value = '';
                    }}
                  />
                </div>
              )}
            </div>
          )}

          <p className="text-xs text-[var(--color-ink-soft)] text-center font-medium max-w-xs">{platform === 'douyin' ? (dyMessage || t('scanWithDouyinApp')) : platform === 'bilibili' ? biliMessage : platform === 'zhihu' ? zhihuMessage : youtubeMessage}</p>
          <div className="w-full flex flex-col gap-1.5 text-xs text-[var(--color-ink-soft)] bg-black/[0.02] p-3 rounded-xl border border-black/5">
            {instructions.map((text, index) => <div key={text} className="flex gap-2"><span className="text-accent font-bold">{index + 1}.</span>{text}</div>)}
          </div>
          {platform === 'douyin' && (dyStatus === 'pending' || dyStatus === 'loading') && <button type="button" onClick={async () => { try { await api.douyinShowWindow(); setDyWindowOpened(true); } catch (error) { console.warn('Show browser failed:', error); } }} className="text-[11px] text-[var(--color-ink-muted)] hover:text-accent transition-colors underline cursor-pointer -mt-1">{dyWindowOpened ? t('windowOpened') : t('needCaptchaOpenWindow')}</button>}
        </>
      )}
      <button type="button" onClick={() => void handleClose()} className="text-xs text-[var(--color-ink-muted)] hover:text-red-500 transition-colors px-4 py-1.5 rounded-lg hover:bg-black/5 cursor-pointer mt-1">{allPlatformsLoggedIn || loginCompleted ? t('close') : t('cancelLogin')}</button>
    </Dialog>
  );
}
