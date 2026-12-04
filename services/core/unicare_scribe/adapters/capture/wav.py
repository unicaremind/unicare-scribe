"""Strict pilot PCM WAV profile, not a general audio decoder.

RIFF framing: https://learn.microsoft.com/en-us/windows/win32/xaudio2/resource-interchange-file-format--riff-
No transcoding, resampling, silence trimming, or clinical interpretation.
"""
from hashlib import sha256
from struct import unpack_from
from ...application.errors import ApplicationError


def inspect_wav(content):
    def check(condition, code='invalid_audio_container'):
        if not condition:
            # Structural metadata only: never log audio bytes, text, identity or tokens.
            import logging, sys
            frame=sys._getframe(1)
            values=frame.f_locals
            size=len(content) if isinstance(content,(bytes,bytearray)) else -1
            riff_size=unpack_from('<I',content,4)[0] if isinstance(content,(bytes,bytearray)) and size>=8 else -1
            numeric={k:values[k] for k in ('pos','size','start','end','chunks','data_size') if type(values.get(k)) is int}
            # Walk only declared chunk headers; log whitelisted names and numeric sizes.
            headers=[]; offset=12
            if isinstance(content,(bytes,bytearray)) and content[8:12]==b'WAVE':
                for _ in range(16):
                    if offset+8>len(content):break
                    name=content[offset:offset+4]
                    count=unpack_from('<I',content,offset+4)[0]
                    item={'offset':offset,'kind':name.decode('ascii') if name in (b'fmt ',b'data',b'JUNK',b'LIST',b'fact') else 'other','declared_bytes':count,'available_bytes':len(content)-offset-8}
                    if name==b'fmt ' and count>=16 and offset+24<=len(content):
                        item['pcm_fields']=unpack_from('<HHIIHH',content,offset+8)
                    headers.append(item)
                    offset+=8+count+(count%2)
            numeric['chunk_headers']=headers
            fmt=values.get('fmt')
            if isinstance(fmt,tuple) and all(type(v) is int for v in fmt):numeric['fmt']=fmt
            logging.getLogger(__name__).warning('wav_rejected code=%s check_line=%s bytes=%s riff_size=%s structure=%s',code,frame.f_lineno,size,riff_size,numeric)
            del frame
            raise ApplicationError(code,422)
    check(type(content) is bytes and 12<=len(content)<=16777216)
    check(content[:4]==b'RIFF' and content[8:12]==b'WAVE','unsupported_audio_format')
    original=content
    # Observed WeChat PCM header bug: both sizes include the 44-byte header,
    # and block alignment is 4 despite mono s16le at 16 kHz / 32000 bytes/s.
    # Recognize the entire signature; do not repair generic truncated files.
    wechat_header=(
        len(content)>44 and (len(content)-44)%2==0
        and content[12:16]==b'fmt ' and unpack_from('<I',content,16)[0]==16
        and content[36:40]==b'data'
        and unpack_from('<I',content,4)[0]==len(content)+36
        and unpack_from('<I',content,40)[0]==len(content)
        and unpack_from('<HHIIHH',content,20)==(1,1,16000,32000,4,16)
    )
    if wechat_header:
        from struct import pack_into
        normalized=bytearray(content)
        pack_into('<I',normalized,4,len(content)-8)
        pack_into('<H',normalized,32,2)
        pack_into('<I',normalized,40,len(content)-44)
        content=bytes(normalized)
    riff_size=unpack_from('<I',content,4)[0]
    # A WeChat device upload advertised a RIFF size exactly 44 bytes too large.
    # Accept only a canonical 44-byte PCM header whose data chunk covers the
    # actual file exactly. Never infer missing samples or ignore trailing bytes.
    canonical_size_quirk=(
        len(content)>=44 and riff_size==len(content)+36
        and content[12:16]==b'fmt ' and unpack_from('<I',content,16)[0]==16
        and content[36:40]==b'data' and unpack_from('<I',content,40)[0]==len(content)-44
    )
    check(riff_size==len(content)-8 or canonical_size_quirk)
    pos=12; fmt=None; data_size=None; chunks=0
    while pos<len(content):
        chunks+=1
        check(chunks<=128 and pos+8<=len(content))
        name=content[pos:pos+4];size=unpack_from('<I',content,pos+4)[0]
        start=pos+8;end=start+size
        check(end+(size%2)<=len(content))
        if name==b'fmt ':
            check(fmt is None and data_size is None)
            check(size in (16,18),'unsupported_audio_format')
            if size==18:check(unpack_from('<H',content,start+16)[0]==0,'unsupported_audio_format')
            fmt=unpack_from('<HHIIHH',content,start)
        elif name==b'data':
            check(fmt is not None and data_size is None)
            data_size=size
        else:
            # Explicit narrow profile: do not interpret playlist/silence extensions.
            check(name==b'JUNK','unsupported_audio_chunk')
        pos=end+(size%2)
    check(fmt is not None and data_size is not None)
    tag,channels,rate,byte_rate,alignment,bits=fmt
    check(tag==1 and channels==1 and bits==16 and rate in (16000,24000,48000),'unsupported_audio_profile')
    check(alignment==2 and byte_rate==rate*alignment)
    check(data_size>0 and data_size%alignment==0,'invalid_audio_frames')
    frames=data_size//alignment
    check(frames<=rate*60,'audio_duration_exceeded')
    return dict(codec='pcm_s16le',container='wav',sample_rate=rate,channels=channels,
                sample_frames=frames,duration_ms=(frames*1000+rate-1)//rate,
                audio_bytes=len(original),audio_sha256=sha256(original).hexdigest())
