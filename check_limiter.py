import os
import sys

import redis
from dotenv import load_dotenv


def main():
    load_dotenv()
    redis_uri = os.getenv("REDIS_URI")
    if not redis_uri:
        print("REDIS_URI is not configured.", file=sys.stderr)
        return 1

    try:
        with redis.Redis.from_url(
            redis_uri, socket_connect_timeout=5, socket_timeout=5
        ) as client:
            client.ping()
    except redis.exceptions.RedisError as error:
        print(f"Redis connection failed ({type(error).__name__}).", file=sys.stderr)
        return 1
    except ValueError:
        print("REDIS_URI is invalid.", file=sys.stderr)
        return 1

    print("Redis connection successful.")
    return 0


if __name__ == "__main__":
    sys.exit(main())