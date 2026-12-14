const loginOrigin = "https://login.dingtalk.com";
const directLogin = ".app-page.app-page-curr .module-confirm > .module-confirm-button.base-comp-button-type-primary:not(.base-comp-button-disabled)";
const signedInAvatar = ".app-page.app-page-curr.app-qr-login-page .module-qrcode-user-avatar";

export function isDingteamLogin(url) {
  return new URL(url).origin === loginOrigin;
}

async function waitForAppOrLogin(page, origin) {
  try {
    await page.waitForFunction(expected => location.origin !== expected ||
      Boolean(document.getElementById("root-master")?.innerText.trim()), origin, {timeout: 12_000});
  } catch (error) {
    // A blank mounted app can still answer the actual provider read. Use that
    // response when the page neither renders content nor redirects to login.
    const mounted = await page.evaluate(expected => location.origin === expected &&
      Boolean(document.getElementById("root-master")?.firstElementChild), origin);
    if (!mounted) throw error;
  }
}

export async function openDingteam(page, entryUrl) {
  const origin = new URL(entryUrl).origin;
  await page.goto(entryUrl, {timeout: 35_000});
  await waitForAppOrLogin(page, origin);
  if (!isDingteamLogin(await page.url())) return "arrived";

  const selectors = {direct: directLogin, avatar: signedInAvatar};
  const findOneClick = ({direct, avatar}) => {
    if (location.origin !== "https://login.dingtalk.com") return null;
    const visible = selector => [...document.querySelectorAll(selector)].filter(node =>
      !node.disabled && node.getClientRects().length && getComputedStyle(node).visibility !== "hidden"
    ).length;
    if (visible(direct) === 1) return direct;
    if (visible(avatar) === 1) return avatar;
    return null;
  };
  try {
    await page.waitForFunction(findOneClick, selectors, {timeout: 5_000});
  } catch (error) {
    const current = await page.url();
    if (isDingteamLogin(current)) return "login_required";
    if (new URL(current).origin !== origin) throw error;
    await waitForAppOrLogin(page, origin);
    return isDingteamLogin(await page.url()) ? "login_required" : "arrived";
  }
  const oneClick = await page.evaluate(findOneClick, selectors);
  if (!oneClick) return "login_required";

  try {
    if (isDingteamLogin(await page.url())) {
      await page.click(oneClick, {timeout: 5_000, label: "使用现有钉钉账号登录"});
    }
    await page.waitForFunction(expected => location.origin === expected,
      origin, {timeout: 12_000});
  } catch (error) {
    if (isDingteamLogin(await page.url())) return "login_required";
    throw error;
  }
  await waitForAppOrLogin(page, origin);
  return isDingteamLogin(await page.url()) ? "login_required" : "arrived";
}

export async function keepDingteamLogin({page, otherTabs}) {
  const title = await page.title();
  return !title || !(await otherTabs()).some(tab =>
    tab.url && isDingteamLogin(tab.url) && tab.title === title);
}
