#!/usr/bin/env node
const fs = require("fs");
const { chromium } = require("playwright");

const output = process.argv[2] || "/tmp/vivo-source.json";

(async () => {
  const browser = await chromium.launch({ channel: "chrome", headless: true });
  const page = await browser.newPage({ locale: "pt-BR" });
  let settled = false;
  let channelsUrl = "";
  let resolvePayload;
  const payload = new Promise((resolve) => { resolvePayload = resolve; });

  page.on("response", async (response) => {
    if (settled || !response.url().includes("/instance/25/service/channels?")) return;
    try {
      const body = await response.text();
      const parsed = JSON.parse(body);
      if (!Array.isArray(parsed.channels) || parsed.channels.length < 20) return;
      settled = true;
      channelsUrl = response.url();
      resolvePayload(parsed);
    } catch (_) {
      // The page may issue the request more than once. Keep waiting for a valid response.
    }
  });

  let navigationError = null;
  for (let attempt = 1; attempt <= 3 && !settled; attempt += 1) {
    try {
      await page.goto(`https://www.vivotv.com.br/tv-guide/now?_apsky=${Date.now()}-${attempt}`, {
        waitUntil: "domcontentloaded",
        timeout: 60000,
      });
      navigationError = null;
    } catch (error) {
      navigationError = error;
      console.warn(`Vivo page attempt ${attempt} failed: ${error.message}`);
      // A slow page can time out after its guide request has already completed.
      if (!settled && attempt < 3) await page.waitForTimeout(attempt * 5000);
    }
  }

  let timeoutHandle;
  const timeout = new Promise((_, reject) => {
    timeoutHandle = setTimeout(() => reject(
      navigationError || new Error("Vivo EPG request was not captured")), 90000);
  });
  const initial = await Promise.race([payload, timeout]);
  clearTimeout(timeoutHandle);
  const candidates = [initial];

  // The Vivo CDN occasionally serves GitHub runners a reduced channel map that
  // omits Globo SP (HDGLO), even though channelMap=3 is requested. Retry from
  // the authenticated page context with a unique URL to bypass that CDN entry.
  for (let attempt = 0; attempt < 3 && !hasChannel(candidates, "HDGLO"); attempt += 1) {
    try {
      const separator = channelsUrl.includes("?") ? "&" : "?";
      const retryUrl = `${channelsUrl}${separator}_apsky=${Date.now()}-${attempt}`;
      const retried = await page.evaluate(async (url) => {
        const response = await fetch(url, { cache: "no-store", credentials: "include" });
        if (!response.ok) throw new Error(`Vivo retry returned ${response.status}`);
        return response.json();
      }, retryUrl);
      if (Array.isArray(retried.channels) && retried.channels.length >= 20) {
        candidates.push(retried);
      }
    } catch (error) {
      console.warn(`Vivo retry ${attempt + 1} failed: ${error.message}`);
    }
  }

  const selected = candidates.sort((a, b) => score(b) - score(a))[0];
  await browser.close();
  if (!hasChannel([selected], "HDGLO")) {
    selected.channels.push({ pid: "LCH57", callLetter: "HDGLO", title: "Globo SP", contents: [] });
  }
  await extendSchedules(selected.channels);
  fs.writeFileSync(output, JSON.stringify(selected));
  const globo = selected.channels.some((channel) => channel.callLetter === "HDGLO");
  console.log(`ok Vivo: ${selected.channels.length} canais; HDGLO: ${globo ? "sim" : "nao"}`);
})().catch((error) => {
  console.error(error);
  process.exit(1);
});

function hasChannel(payloads, callLetter) {
  return payloads.some((payload) =>
    payload.channels.some((channel) => channel.callLetter === callLetter));
}

function score(payload) {
  const hasGloboSp = payload.channels.some((channel) => channel.callLetter === "HDGLO");
  return payload.channels.length + (hasGloboSp ? 10000 : 0);
}

async function extendSchedules(channels) {
  const byPid = new Map(channels.filter(c => /^LCH\d+$/i.test(c.pid)).map(c => [
    c.pid.toUpperCase(),
    new Map((c.contents || []).map(item => [Number(item.emissionDate?.start), item])),
  ]));
  const ids = [...byPid.keys()];
  const now = Math.floor(Date.now() / 1000);
  const windowStart = Math.floor(now / 3600) * 3600 - 6 * 3600;
  const jobs = [];
  for (let day = 0; day < 3; day++) {
    for (let i = 0; i < ids.length; i += 12) {
      jobs.push([ids.slice(i, i + 12), windowStart + day * 86400]);
    }
  }
  let failed = 0;
  async function worker() {
    while (jobs.length) {
      const [batch, start] = jobs.shift();
      for (let attempt = 0; attempt < 2; attempt++) {
        try {
          for await (const item of fetchSchedule(batch, start)) {
            const programs = byPid.get(item.LiveChannelPid?.toUpperCase());
            if (!programs || !item.Title || !(Number(item.End) > Number(item.Start))) continue;
            const existing = programs.get(Number(item.Start));
            const frames = (item.Images || {}).VideoFrame || [];
            const banner = (item.Images || {}).Banner || [];
            programs.set(Number(item.Start), {
              ...existing,
              title: item.Title,
              description: item.Description || existing?.description || "",
              emissionDate: { start: item.Start, end: item.End },
              image: existing?.image?.url ? existing.image : { url: (frames[0] || banner[0] || {}).Url || "" },
              liveChannel: existing?.liveChannel || { pid: item.LiveChannelPid, title: item.ChannelName, callLetter: item.CallLetter },
              ageRating: existing?.ageRating || { code: "" },
              genres: existing?.genres || [],
            });
          }
          break;
        } catch (error) {
          if (attempt === 1) { failed++; console.warn(`Vivo schedule batch failed: ${error.message}`); }
          else await new Promise(resolve => setTimeout(resolve, 1000));
        }
      }
    }
  }
  await Promise.all(Array.from({ length: 4 }, worker));
  for (const channel of channels) {
    const programs = byPid.get(channel.pid?.toUpperCase());
    if (programs) channel.contents = [...programs.values()].sort((a, b) => a.emissionDate.start - b.emissionDate.start);
  }
  console.log(`Vivo expanded schedule: ${ids.length} channels, ${failed} batches failed`);
}

async function* fetchSchedule(ids, start) {
  const endpoint = "https://contentapi-br.cdn.telefonica.com/25/default/pt-BR/schedules";
  for (let offset = 0; offset < 3000; offset += 1000) {
    const params = new URLSearchParams({
      ca_deviceTypes: "null|401",
      ca_channelmaps: "3|null",
      fields: "Pid,Title,Description,ChannelName,ChannelNumber,CallLetter,Start,End,LiveChannelPid,LiveProgramPid,SeriesId,SeasonNumber,images.videoFrame,images.banner,AgeRatingPid",
      orderBy: "START_TIME:a",
      filteravailability: "false",
      starttime: String(start),
      endtime: String(start + (24 * 60 * 60)),
      livechannelpids: ids.join(",").toLowerCase(),
      offset: String(offset),
      limit: "1000",
    });
    const response = await fetch(`${endpoint}?${params}`, {
      headers: { "User-Agent": "Mozilla/5.0 APSKY-EPG" },
      signal: AbortSignal.timeout(12000),
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    if (!Array.isArray(data.Content)) throw new Error("unexpected Vivo schedule response");
    yield* data.Content;
    if (data.Content.length < 1000) return;
  }
  throw new Error("Vivo schedule pagination limit exceeded");
}
