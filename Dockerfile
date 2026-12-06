FROM python:3.12-slim

WORKDIR /code

COPY requirements.txt /code/requirements.txt
RUN pip install --no-cache-dir -r /code/requirements.txt

COPY . /code

ENV PYTHONPATH=/code
ENV HW4_LLM=scripted
ENV HW4_CONTEXT_DIET=1

EXPOSE 8000

CMD ["python", "-m", "uvicorn", "src.hw4.api:app", "--host", "0.0.0.0", "--port", "8000"]
