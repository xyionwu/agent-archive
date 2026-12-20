from contextlib import contextmanager
import os
import re

from .fs import Failure, check, digest, encode


class OSS:
    def __init__(self, spec, config_dir=None):
        try:
            import oss2
        except ImportError:
            raise Failure('SDK_MISSING') from None
        self.sdk = oss2
        profile = spec.get('credential_profile','OSS')
        check(re.fullmatch('[A-Z][A-Z0-9_]*', profile), 'CONFIG_INVALID')
        if spec.get('credential_source', 'environment') == 'user_file':
            from .credentials import profile as read_profile
            check(config_dir is not None, 'CONFIG_INVALID')
            key, secret, endpoint = read_profile(config_dir/'credentials.env', profile)
        else:
            check(spec.get('credential_source', 'environment') == 'environment', 'CONFIG_INVALID')
            key, secret, endpoint = [os.getenv(profile+'_'+field) for field in
                                     ('ACCESS_KEY_ID','ACCESS_KEY_SECRET','ENDPOINT')]
        check(key and secret and endpoint, 'CREDENTIALS_MISSING')
        self._sensitive = (key, secret)
        host = endpoint.removeprefix('https://').removeprefix('http://').rstrip('/')
        bucket = spec['bucket']
        self.prefix = spec['prefix']
        check(re.fullmatch(r'oss-[a-z0-9-]+\.aliyuncs\.com', host)
              and re.fullmatch('[a-z0-9-]{3,63}', bucket)
              and re.fullmatch(r'([A-Za-z0-9_-][A-Za-z0-9_.-]*/)+', self.prefix),
              'CONFIG_INVALID')
        self.sid = digest(encode(['oss',host,bucket,self.prefix]))
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry
        retries = Retry(total=3, backoff_factor=0.5, allowed_methods={'GET','HEAD'},
                        status_forcelist=(502,503,504))
        session = oss2.Session(adapter=HTTPAdapter(max_retries=retries))
        session.session.trust_env = False
        self.bucket = oss2.Bucket(oss2.Auth(key,secret),'https://'+host,bucket,
                                  session=session,connect_timeout=30,enable_crc=False)

    @contextmanager
    def errors(self):
        try:
            yield
        except self.sdk.exceptions.ServerError as exc:
            if exc.status == 404 and exc.code=='NoSuchKey':
                raise FileNotFoundError(2,'missing object') from None
            if exc.status == 409 and exc.code=='FileAlreadyExists':
                raise Failure('OBJECT_EXISTS') from None
            raise Failure('OSS_HTTP_'+str(exc.status)) from None
        except self.sdk.exceptions.RequestError as exc:
            if isinstance(exc.exception, TimeoutError) or 'Timeout' in type(exc.exception).__name__:
                raise Failure('OSS_TIMEOUT') from None
            if type(exc.exception).__name__ in ('ConnectionError','SSLError','ProxyError'):
                raise Failure('OSS_CONNECTION_ERROR') from None
            raise Failure('OSS_IO_ERROR') from None
        except self.sdk.exceptions.OssError:
            raise Failure('OSS_IO_ERROR') from None

    def put(self,key,stream,size):
        check(size <= 5*1024**3, 'OBJECT_TOO_LARGE')
        with self.errors():
            result = self.bucket.put_object(self.prefix+key,stream if size else b'',headers={
                'x-oss-forbid-overwrite':'true','Content-Length':str(size),
                'Content-Type':'application/octet-stream'})
            version = result.headers.get('x-oss-version-id')
            check(version != 'null', 'VERSIONING_SUSPENDED')
            return version

    @contextmanager
    def get(self,key,version=None):
        params = {'versionId':version} if version else {}
        with self.errors():
            with self.bucket.get_object(self.prefix+key,params=params) as stream:
                if version:
                    check(stream.headers.get('x-oss-version-id') == version)
                yield stream

    def ids(self):
        prefix = self.prefix+'v1/archives/'
        with self.errors():
            for obj in self.sdk.ObjectIterator(self.bucket,prefix=prefix):
                key = obj.key[len(prefix):]
                if key.count('/')==1 and key.endswith('/COMMITTED'):
                    yield key.split('/')[0]

    def event_keys(self, prefix):
        with self.errors():
            return [obj.key[len(self.prefix):] for obj in
                    self.sdk.ObjectIterator(self.bucket, prefix=self.prefix + prefix)]

    def check_events(self):
        # Forbid-overwrite does not serialize writers in a versioned bucket.
        with self.errors():
            check(self.bucket.get_bucket_versioning().status is None, 'VERSIONING_UNSUPPORTED')

    def check_release(self):
        self.check_events()
        with self.errors():
            try:
                rules = self.bucket.get_bucket_lifecycle().rules
            except self.sdk.exceptions.NoSuchLifecycle:
                return
            check(not any(r.status=='Enabled' and r.expiration is not None and
                          (self.prefix.startswith(r.prefix or '') or
                           (r.prefix or '').startswith(self.prefix)) for r in rules),
                  'EXPIRES_OR_UNKNOWN')

    def remove(self, key):
        check(re.fullmatch(r'v1/archives/arc_[0-9a-f]{32}/'
                           r'(COMMITTED|inventory\.jsonl|objects/[0-9]{8,})', key),
              'POLICY_DENIED')
        with self.errors():
            target = self.prefix + key
            self.bucket.delete_object(target)
            check(not self.bucket.object_exists(target), 'PURGE_INCOMPLETE')
