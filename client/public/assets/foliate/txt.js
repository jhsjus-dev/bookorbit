const MIME = 'application/xhtml+xml'
const CHUNK_SIZE = 30000

const escapeHTML = (text) =>
  text.replace(/[&<>"']/g, (char) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  })[char])

async function decodeText(blob) {
  const bytes = new Uint8Array(await blob.arrayBuffer())

  if (bytes.length >= 2 && bytes[0] === 0xff && bytes[1] === 0xfe)
    return new TextDecoder('utf-16le').decode(bytes.subarray(2))

  if (bytes.length >= 2 && bytes[0] === 0xfe && bytes[1] === 0xff)
    return new TextDecoder('utf-16be').decode(bytes.subarray(2))

  const content = bytes.length >= 3 &&
    bytes[0] === 0xef && bytes[1] === 0xbb && bytes[2] === 0xbf
    ? bytes.subarray(3)
    : bytes

  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(content)
  } catch {
    try {
      return new TextDecoder('euc-kr').decode(content)
    } catch {
      return new TextDecoder('utf-8').decode(content)
    }
  }
}

function splitText(text) {
  const chunks = []
  let start = 0

  while (start < text.length) {
    let end = Math.min(start + CHUNK_SIZE, text.length)

    if (end < text.length) {
      const newline = text.lastIndexOf('\n', end)
      if (newline > start + 5000) end = newline + 1
    }

    chunks.push(text.slice(start, end))
    start = end
  }

  return chunks.length ? chunks : ['']
}

export const makeTXT = async (blob) => {
  const text = await decodeText(blob)
  const title = (blob.name || 'Text document').replace(/\.txt$/i, '')
  const urls = []

  const sectionData = splitText(text).map((chunk, index) => {
    const heading = sectionDataTitle(title, index)
    const html = `<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml">
<head>
<meta charset="utf-8"/>
<title>${escapeHTML(heading)}</title>
<style>
body { white-space: pre-wrap; overflow-wrap: anywhere; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; font-size: inherit; font-weight: inherit; font-style: inherit; }
</style>
</head>
<body><pre>${escapeHTML(chunk)}</pre></body>
</html>`
    const url = URL.createObjectURL(new Blob([html], { type: MIME }))
    urls.push(url)

    return {
      title: heading,
      load: () => url,
      createDocument: () => new DOMParser().parseFromString(html, MIME),
      size: chunk.length,
      linear: 'yes',
    }
  })

  function sectionDataTitle(bookTitle, index) {
    return index === 0 ? bookTitle : `${bookTitle} — ${index + 1}`
  }

  const book = {
    metadata: {
      title,
      identifier: null,
      language: null,
      author: [],
      description: null,
    },
    sections: sectionData.map((section, index) => ({
      id: index,
      load: section.load,
      createDocument: section.createDocument,
      size: section.size,
      linear: section.linear,
    })),
    toc: sectionData.map((section, index) => ({
      label: section.title,
      href: String(index),
      subitems: null,
    })),
    resolveHref: (href) => {
      const [section, fragment] = href.split('#')
      return {
        index: Number(section) || 0,
        anchor: fragment ? (doc) => doc.getElementById(fragment) : null,
      }
    },
    splitTOCHref: (href) => href?.split('#').map(Number) ?? [],
    getTOCFragment: (doc, id) => doc.getElementById(id),
    destroy: () => urls.forEach((url) => URL.revokeObjectURL(url)),
  }

  return book
}
