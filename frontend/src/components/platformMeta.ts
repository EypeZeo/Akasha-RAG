import type { PlatformKind } from '../api';

/**
 * 平台展示元信息的唯一事实来源。
 *
 * 以前各组件用 `platform === 'bilibili' ? bilibili.svg : douyin.svg` 这类三元表达式选图标，
 * 新增第四个平台（youtube）时就会静默落到抖音图标上——这种“看起来正常”的错误最难发现。
 * 所以这里不写任何 `else` / `?? douyin` 兜底：
 * - 兜底成抖音 = 把“未知平台”伪装成“已知平台”，上报数据/埋点都会被污染；
 * - 返回 undefined 能让调用方显式决定降级（不渲染图标、渲染占位、或直接报错），
 *   问题暴露在开发期而不是上线后。
 * 新增平台时只需在此表补一行，组件不用改。
 */

/** 平台展示顺序：登录弹窗的标签页顺序就是它。 */
export const PLATFORM_ORDER: PlatformKind[] = ['douyin', 'bilibili', 'zhihu', 'youtube'];

/** 平台图标（public 下的静态资源）。 */
export const PLATFORM_ICONS: Record<PlatformKind, string> = {
  douyin: '/platform-icons/douyin.svg',
  bilibili: '/platform-icons/bilibili.svg',
  zhihu: '/platform-icons/zhihu.svg',
  youtube: '/platform-icons/youtube.svg',
};

/** 查图标；未知平台返回 undefined，调用方自行决定降级（不要默认成抖音）。 */
export function platformIcon(platform: string | undefined | null): string | undefined {
  if (!platform) return undefined;
  return PLATFORM_ICONS[platform as PlatformKind];
}


/** 各平台文案键：组件的 `t(PLATFORM_LABEL_KEYS[id])` 直接可用。 */
export const PLATFORM_LABEL_KEYS: Record<PlatformKind, string> = {
  douyin: 'platformDouyin',
  bilibili: 'platformBilibili',
  zhihu: 'platformZhihu',
  youtube: 'platformYoutube',
};

/** 查文案键；未知平台返回 undefined（不是 'platformDouyin'）。 */
export function platformLabelKey(platform: string | undefined | null): string | undefined {
  if (!platform) return undefined;
  return PLATFORM_LABEL_KEYS[platform as PlatformKind];
}
